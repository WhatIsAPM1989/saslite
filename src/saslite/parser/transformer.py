"""Lark parse tree transformer — converts parse tree to SASLite AST nodes."""

from __future__ import annotations

import re
from dataclasses import fields, replace
from typing import Any

from lark import Transformer, Token, Tree

from saslite.ast.base import Node, Span
from saslite.ast.expressions import (
    LiteralNode, VariableNode, BinaryOpNode, UnaryOpNode, FunctionCallNode,
    CaseNode, BetweenNode, LikeNode, ExistsNode, ArrayRefNode,
    CalculatedNode, ScalarSubqueryNode,
)
from saslite.ast.program import ProgramNode, FilenameNode, LibnameNode, OptionsNode
from saslite.ast.data_step import (
    DataStepNode, SetNode, DatasetRefNode, AssignNode, IfNode, DoNode,
    OutputNode, DeleteNode, StopNode, AbortCancelNode, RetainNode, WhereNode, KeepNode,
    DropNode, RenameNode, FormatNode, FormatResetNode, InformatResetNode,
    LabelNode, MergeNode, ArrayNode,
    InputNode, InfileNode, SubstrAssignNode, LengthNode, AttribNode, PutNode,
    PutItemNode,
    UpdateDataNode, CallSymputNode,
)
from saslite.ast.sql import (
    ProcSqlNode, SelectNode, SelectColumnNode, FromTableNode, JoinNode,
    CreateTableNode, InsertNode, UpdateSqlNode, DeleteSqlNode, OrderItemNode,
    SetOperationNode,
)
from saslite.ast.proc import ProcNode, VarListNode, ByNode, ClassNode, FreqTableSpec


def _non_tokens(items: list[Any]) -> list[Any]:
    """Filter out Token instances from a list of items."""
    return [item for item in items if not isinstance(item, Token) and item is not None]


def _span_from_tree(tree: Tree | Token) -> Span:
    """Extract span info from a Lark tree/token."""
    if hasattr(tree, "line") and hasattr(tree, "column"):
        return Span(start_line=tree.line, start_col=tree.column)
    if hasattr(tree, "meta") and hasattr(tree.meta, "line"):
        return Span(
            start_line=tree.meta.line,
            start_col=tree.meta.column,
            end_line=getattr(tree.meta, "end_line", 0),
            end_col=getattr(tree.meta, "end_column", 0),
        )
    return Span()


def _get_text(node: Any) -> str:
    """Extract text from a Lark token or tree."""
    if isinstance(node, Token):
        return str(node)
    # Handle already-transformed AST nodes
    if hasattr(node, "name"):
        return str(node.name)
    if isinstance(node, Tree):
        if node.data == "name" and node.children:
            return str(node.children[0])
        if node.data == "qualified_name" and node.children:
            parts = [str(c) for c in node.children if isinstance(c, Token)]
            return ".".join(parts)
    if isinstance(node, str):
        return node
    return str(node)


def _report_style_parts(value: str) -> tuple[str, str]:
    """Return the STYLE target and declaration body from PROC REPORT syntax."""
    match = re.fullmatch(
        r"\s*STYLE\s*\(\s*(REPORT|HEADER|COLUMN)\s*\)\s*=\s*"
        r"(?:\{(.*)\}|\[(.*)\])\s*",
        value,
        flags=re.IGNORECASE,
    )
    if match is None:
        return "", ""
    return match.group(1).upper(), (match.group(2) or match.group(3) or "").strip()


def _get_name(node: Any) -> str:
    """Get a NAME token value."""
    if isinstance(node, Token):
        return str(node)
    if hasattr(node, "name"):
        return str(node.name)
    if isinstance(node, str):
        return node
    return str(node).upper() if hasattr(node, "__str__") else ""


def _clean_token_value(value: Any) -> Any:
    """Convert a Lark token or transformed value into a Python option value."""
    if isinstance(value, (int, float, bool)):
        return value

    if isinstance(value, Token):
        text = str(value)
        token_type = getattr(value, "type", "")
        if token_type == "NUMBER":
            try:
                number = float(text)
                return int(number) if number.is_integer() else number
            except ValueError:
                return text
    else:
        text = _get_text(value)

    if isinstance(text, str) and len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
        return text[1:-1]
    return text


class SasTransformer(Transformer):
    """Transform Lark parse tree into SASLite AST."""

    def __init__(self) -> None:
        super().__init__()
        self._source_name = ""
        self._line_map: dict[int, int] = {}

    def set_source_context(
        self,
        *,
        source_name: str,
        line_map: dict[int, int],
    ) -> None:
        self._source_name = source_name
        self._line_map = line_map

    def _call_userfunc(self, tree: Tree, new_children: list[Any] | None = None) -> Any:
        result = super()._call_userfunc(tree, new_children)
        if isinstance(result, Node) and result.span.start_line == 0:
            span = _span_from_tree(tree)
            if self._line_map:
                mapped_line = self._line_map.get(span.start_line, 0)
                mapped_end_line = self._line_map.get(span.end_line, mapped_line)
                span.start_line = mapped_line
                span.end_line = mapped_end_line
            if span.start_line > 0:
                span.source = self._source_name
            result.span = span
        return result

    # ── Top level ──────────────────────────────────

    def start(self, items: list[Any]) -> ProgramNode:
        steps = [item for item in items if item is not None]
        return ProgramNode(steps=steps)

    def statement(self, items: list[Any]) -> Any:
        return items[0] if items else None

    def empty_stmt(self, items: list[Any]) -> None:
        return None

    # ── ODS routing ────────────────────────────────

    def ods_output_item(self, items: list[Any]) -> tuple[str, DatasetRefNode]:
        table = next(
            (str(item).upper() for item in items
             if isinstance(item, Token) and item.type == "NAME"),
            "",
        )
        target = next(
            (item for item in items if isinstance(item, DatasetRefNode)),
            DatasetRefNode(name=""),
        )
        return table, target

    def ods_output(self, items: list[Any]) -> ProcNode:
        table_items = [
            item for item in items
            if isinstance(item, tuple) and len(item) == 2 and item[0]
        ]
        tables = {
            name: target
            for name, target in table_items
        }
        return ProcNode(
            proc_name="ODS",
            options={
                "ACTION": "OUTPUT",
                "TABLES": tables,
                "TABLE_ITEMS": table_items,
            },
        )

    def ods_output_close(self, items: list[Any]) -> ProcNode:
        return ProcNode(proc_name="ODS", options={"ACTION": "OUTPUT_CLOSE"})

    def ods_control(self, items: list[Any]) -> ProcNode:
        parts = [
            item for item in items
            if isinstance(item, str) and not isinstance(item, Token)
        ]
        destination = parts[0].upper() if parts else ""
        values = parts[1:]
        options: dict[str, Any] = {
            "ACTION": "CONTROL",
            "DESTINATION": destination,
        }
        position = 0
        while position < len(values):
            key = values[position].upper()
            if key == "=":
                position += 1
                continue
            if position + 1 < len(values) and values[position + 1] == "=":
                value_position = position + 2
                if value_position < len(values):
                    options[key] = _clean_token_value(values[value_position])
                    position = value_position + 1
                    continue
            options[key] = True
            position += 1
        return ProcNode(proc_name="ODS", options=options)

    def ods_control_name(self, items: list[Any]) -> str:
        return _get_text(items[0]).upper() if items else ""

    def ods_control_value(self, items: list[Any]) -> str:
        return _get_text(items[0]) if items else ""

    def data_stmt(self, items: list[Any]) -> Any:
        """Unwrap data_stmt — return the inner statement."""
        return items[0] if items else None

    def macro_let(self, items: list[Any]) -> None:
        # Handled by MacroExpander, not by parser
        return None

    def primary(self, items: list[Any]) -> Any:
        """Handle parenthesized expressions: ( expr ).
        Unwrap the parentheses and return the inner expression."""
        non_tok = _non_tokens(items)
        return non_tok[0] if non_tok else None

    # ── Parenthesized expressions ────────────────────

    # Lark with Earley parser may produce intermediate Tree nodes for
    # "( expr )" rules. The default transformer just passes them through.
    # We need to unwrap them so the inner expression is returned directly.
    # This is handled by the ? prefix on expr/or_expr/etc. in the grammar,
    # but sometimes Earley still produces a Tree for the "(" or_expr ")" rule.
    # The default Transformer behavior for unknown rules is to return a Tree,
    # so we override the default to recursively unwrap.

    # ── Expressions ────────────────────────────────

    def binop(self, items: list[Any]) -> BinaryOpNode:
        left = items[0]
        op_token = items[1] if len(items) > 1 else ""
        right = items[2] if len(items) > 2 else items[1] if len(items) > 1 else None
        op = _get_text(op_token).upper() if op_token else ""
        return BinaryOpNode(op=op, left=left, right=right)

    def le_spaced(self, items: list[Any]) -> BinaryOpNode:
        non_tokens = _non_tokens(items)
        return BinaryOpNode(op="<=", left=non_tokens[0], right=non_tokens[1])

    def ge_spaced(self, items: list[Any]) -> BinaryOpNode:
        non_tokens = _non_tokens(items)
        return BinaryOpNode(op=">=", left=non_tokens[0], right=non_tokens[1])

    def unaryop(self, items: list[Any]) -> UnaryOpNode:
        if len(items) == 1:
            return UnaryOpNode(op="NOT", operand=items[0])
        op = _get_text(items[0])
        return UnaryOpNode(op=op, operand=items[1])

    def number(self, items: list[Any]) -> LiteralNode:
        text = _get_text(items[0])
        # Always use float for scientific notation, decimals, or leading dot
        if "." in text or "e" in text.lower():
            return LiteralNode(value=float(text), literal_type="number")
        return LiteralNode(value=int(text), literal_type="number")

    def missing_numeric(self, items: list[Any]) -> LiteralNode:
        return LiteralNode(value=float("nan"), literal_type="missing")

    def string(self, items: list[Any]) -> LiteralNode:
        text = _get_text(items[0])
        # Strip quotes
        if (text.startswith("'") and text.endswith("'")) or (
            text.startswith('"') and text.endswith('"')
        ):
            quote = text[0]
            text = text[1:-1].replace(quote * 2, quote)
        return LiteralNode(value=text, literal_type="string")

    def null_val(self, items: list[Any]) -> LiteralNode:
        return LiteralNode(value=None, literal_type="missing")

    def date_literal(self, items: list[Any]) -> LiteralNode:
        """SAS date/time/datetime literal: '01JAN2020'd, '12:00't, ...dt."""
        text = _get_text(items[0])
        m = None
        import re as _re
        m = _re.match(r"^(['\"])(.*)\1(dt|d|t)$", text, flags=_re.IGNORECASE)
        if not m:
            return LiteralNode(value=text, literal_type="string")
        inner, kind = m.group(2), m.group(3).lower()
        from saslite.functions.convert_funcs import input_sas
        if kind == "d":
            val = input_sas(inner, "DATE9.")
        elif kind == "dt":
            val = input_sas(inner, "DATETIME.")
        else:  # 't' — time literal hh:mm[:ss]
            parts = inner.split(":")
            try:
                h = int(parts[0])
                mi = int(parts[1]) if len(parts) > 1 else 0
                se = float(parts[2]) if len(parts) > 2 else 0.0
                val = h * 3600 + mi * 60 + se
            except (ValueError, IndexError):
                val = float("nan")
        return LiteralNode(value=val, literal_type="number")

    def hex_literal(self, items: list[Any]) -> LiteralNode:
        """SAS hexadecimal character literal, for example ``"A0"x``."""
        text = _get_text(items[0])
        hexadecimal = text[1:-2]
        try:
            value = bytes.fromhex(hexadecimal).decode("latin-1")
        except (ValueError, UnicodeDecodeError):
            value = ""
        return LiteralNode(value=value, literal_type="string")

    def name(self, items: list[Any]) -> VariableNode:
        return VariableNode(name=_get_name(items[0]))

    def qualified_name(self, items: list[Any]) -> VariableNode:
        parts = [_get_name(c) for c in items if c is not None and _get_text(c) != "."]
        return VariableNode(name=".".join(parts))

    def func_call(self, items: list[Any]) -> FunctionCallNode:
        name = _get_name(items[0])
        # With keep_all_tokens: [NAME, '(', func_args?, ')']
        # Find the args list
        args = []
        for item in items[1:]:
            if isinstance(item, list):
                args = item
                break
        return FunctionCallNode(name=name.upper(), args=args)

    def presentation_stmt(self, items: list[Any]) -> None:
        return None

    def func_args(self, items: list[Any]) -> list[Any]:
        return [item for item in items
                if item is not None and not isinstance(item, Token)]

    def omitted_func_arg(self, items: list[Any]) -> LiteralNode:
        return LiteralNode(value="", literal_type="string")

    def star_arg(self, items: list[Any]) -> LiteralNode:
        return LiteralNode(value="*", literal_type="string")

    def of_array_arg(self, items: list[Any]) -> FunctionCallNode:
        """OF arr[*] / OF arr{*} — expand to all array elements at evaluation time."""
        name = ""
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t.upper() == "OF" or t in ("[", "]", "{", "}", "*"):
                    continue
                if not name:
                    name = t.upper()
        return FunctionCallNode(name="_OF_ARRAY_", args=[LiteralNode(value=name, literal_type="string")])

    def expr_arg(self, items: list[Any]) -> Any:
        return items[0] if items else None

    def function_format(self, items: list[Any]) -> str:
        """Return a trailing-dot format/informat used as a function argument."""
        return self.format_spec(items)

    @staticmethod
    def _format_literal(items: list[Any]) -> LiteralNode:
        value = next(
            (item for item in items
             if isinstance(item, str) and not isinstance(item, Token)),
            "",
        )
        return LiteralNode(value=value, literal_type="string")

    def format_arg(self, items: list[Any]) -> LiteralNode:
        return self._format_literal(items)

    def suppress_notes_format_arg(self, items: list[Any]) -> LiteralNode:
        """INPUT ?? suppresses diagnostics but does not alter the informat."""
        return self._format_literal(items)

    def expr_list(self, items: list[Any]) -> list[Any]:
        return _non_tokens(items)

    def in_expr_list(self, items: list[Any]) -> list[Any]:
        return _non_tokens(items)

    def name_list(self, items: list[Any]) -> list[str]:
        names: list[str] = []
        for item in items:
            if isinstance(item, list):
                names.extend(item)
            elif item is not None and str(item) != "-":
                names.append(_get_name(item))
        return names

    def numbered_name_range(self, items: list[Any]) -> list[str]:
        """Expand SAS numbered variable lists such as COL1-COL28."""
        names = [str(item) for item in items
                 if isinstance(item, Token) and str(item) != "-"]
        if len(names) != 2:
            return names
        left, right = names
        left_match = re.fullmatch(r"(.*?)(\d+)", left)
        right_match = re.fullmatch(r"(.*?)(\d+)", right)
        if not left_match or not right_match or left_match.group(1).upper() != right_match.group(1).upper():
            return names
        start, end = int(left_match.group(2)), int(right_match.group(2))
        step = 1 if end >= start else -1
        prefix = left_match.group(1)
        return [f"{prefix}{number}" for number in range(start, end + step, step)]

    def name_prefix(self, items: list[Any]) -> str:
        """Preserve SAS prefix lists such as KEEP COL:."""
        name = next(
            (str(item) for item in items
             if isinstance(item, Token) and str(item) != ":"),
            "",
        )
        return f"{name}:"

    def in_list(self, items: list[Any]) -> FunctionCallNode:
        # Rewrite as IN function call
        non_tok = _non_tokens(items)
        expr = non_tok[0] if non_tok else None
        values = non_tok[1] if len(non_tok) > 1 else []
        return FunctionCallNode(name="IN", args=[expr] + (values if isinstance(values, list) else [values]))

    def not_in_list(self, items: list[Any]) -> UnaryOpNode:
        non_tok = _non_tokens(items)
        expr = non_tok[0] if non_tok else None
        values = non_tok[1] if len(non_tok) > 1 else []
        return UnaryOpNode(
            op="NOT",
            operand=FunctionCallNode(
                name="IN",
                args=[expr] + (values if isinstance(values, list) else [values]),
            ),
        )

    def like_op(self, items: list[Any]) -> LikeNode:
        non_tok = _non_tokens(items)
        return LikeNode(expr=non_tok[0], pattern=non_tok[1])

    def not_like_op(self, items: list[Any]) -> LikeNode:
        non_tok = _non_tokens(items)
        return LikeNode(expr=non_tok[0], pattern=non_tok[1], negated=True)

    def contains_op(self, items: list[Any]) -> BinaryOpNode:
        non_tok = _non_tokens(items)
        return BinaryOpNode(op="CONTAINS", left=non_tok[0], right=non_tok[1])

    def not_contains_op(self, items: list[Any]) -> UnaryOpNode:
        non_tok = _non_tokens(items)
        return UnaryOpNode(
            op="NOT",
            operand=BinaryOpNode(
                op="CONTAINS", left=non_tok[0], right=non_tok[1]
            ),
        )

    def between_op(self, items: list[Any]) -> BetweenNode:
        non_tok = _non_tokens(items)
        return BetweenNode(expr=non_tok[0], low=non_tok[1], high=non_tok[2])

    def not_between_op(self, items: list[Any]) -> UnaryOpNode:
        non_tok = _non_tokens(items)
        return UnaryOpNode(op="NOT", operand=BetweenNode(expr=non_tok[0], low=non_tok[1], high=non_tok[2]))

    def is_null(self, items: list[Any]) -> BinaryOpNode:
        return BinaryOpNode(op="IS NULL", left=items[0], right=LiteralNode(value=None, literal_type="missing"))

    def is_not_null(self, items: list[Any]) -> BinaryOpNode:
        return BinaryOpNode(op="IS NOT NULL", left=items[0], right=LiteralNode(value=None, literal_type="missing"))

    def case_expr(self, items: list[Any]) -> CaseNode:
        # items: [CASE_token, expr?, (cond, result)..., ELSE?, else_result, END_token]
        conditions = []
        results = []
        else_result = None
        case_expr_val = None  # For simple CASE: the expression after CASE

        # Collect non-token, non-tuple items to detect the case expression
        non_tok_items = [it for it in items if it is not None and not isinstance(it, Token) and not (isinstance(it, tuple) and len(it) == 2)]

        for item in items:
            if isinstance(item, tuple) and len(item) == 2:
                conditions.append(item[0])
                results.append(item[1])
            elif item is not None and not isinstance(item, Token):
                # Could be case_expr or else_result
                if case_expr_val is None and not any(isinstance(it, tuple) for it in items if it is item):
                    pass  # handled below

        # Determine if simple CASE: expression appears before any WHEN tuple
        for item in items:
            if item is None or isinstance(item, Token):
                continue
            if isinstance(item, tuple) and len(item) == 2:
                break  # first WHEN found, no case_expr
            # First non-token, non-tuple item before any WHEN = case_expr
            case_expr_val = item
            break

        if case_expr_val is not None:
            # Simple CASE: rewrite WHEN values as comparisons
            new_conditions = []
            for cond in conditions:
                new_conditions.append(BinaryOpNode(op="=", left=case_expr_val, right=cond))
            conditions = new_conditions

        # ELSE result is the last non-token, non-tuple item after all WHENs
        for item in reversed(items):
            if item is None or isinstance(item, Token):
                continue
            if isinstance(item, tuple) and len(item) == 2:
                break
            else_result = item
            break

        return CaseNode(conditions=conditions, results=results, else_result=else_result)

    def case_when(self, items: list[Any]) -> tuple[Any, Any]:
        non_tok = _non_tokens(items)
        # items[0] = WHEN condition, items[1] = THEN result
        return (non_tok[0], non_tok[1]) if len(non_tok) >= 2 else (non_tok[0], None)

    # ── DATA step ──────────────────────────────────

    def data_step(self, items: list[Any]) -> DataStepNode:
        # With keep_all_tokens, items include DATA, dataset_target+, ;, data_stmt*, RUN, ;
        targets: list[str] = []
        target_options: dict[str, dict[str, Any]] = {}
        statements = []
        for item in items:
            if isinstance(item, Token):
                continue  # Skip keyword/punctuation tokens
            if isinstance(item, VariableNode) and not statements:
                targets.append(item.name)
            elif isinstance(item, DatasetRefNode) and not statements:
                qualified = (
                    f"{item.libref}.{item.name}"
                    if item.libref.upper() != "WORK"
                    else item.name
                )
                targets.append(qualified)
                target_options[qualified] = {
                    key: value for option in item.options for key, value in option.items()
                }
            elif hasattr(item, '__class__') and item.__class__.__name__ == 'DataStepNode':
                # Shouldn't happen, but handle it
                pass
            elif item is not None:
                statements.append(item)
        target = targets[0] if targets else "_NULL_"
        return DataStepNode(
            target=target,
            target_options=target_options.pop(target, {}),
            statements=statements,
            extra_targets=targets[1:],
            extra_target_options=target_options,
        )

    def output_dataset_label(self, items: list[Any]) -> dict[str, str | None]:
        label = self.string(items[-1:]).value.rstrip()
        return {"LABEL": label or None}

    def dataset_target(self, items: list[Any]) -> Any:
        name_node = next(
            (
                item for item in items
                if isinstance(item, VariableNode)
            ),
            VariableNode(name=""),
        )
        options = [item for item in items if isinstance(item, dict)]
        if not options:
            return name_node
        name = name_node.name
        if "." in name:
            libref, member = name.split(".", 1)
            return DatasetRefNode(
                name=member.upper(),
                libref=libref.upper(),
                options=options,
            )
        return DatasetRefNode(name=name.upper(), options=options)

    def set_stmt(self, items: list[Any]) -> SetNode:
        datasets = [item for item in items if item is not None and not isinstance(item, Token)]
        end_var = ""
        for index, item in enumerate(items):
            if isinstance(item, Token) and str(item).upper() == "END":
                for candidate in items[index + 1:]:
                    if isinstance(candidate, Token) and str(candidate) not in ("=", ";"):
                        end_var = str(candidate)
                        break
                break
        return SetNode(datasets=datasets, end_var=end_var)

    def merge_stmt(self, items: list[Any]) -> MergeNode:
        datasets = _non_tokens(items)
        return MergeNode(datasets=datasets)

    def by_stmt(self, items: list[Any]) -> ByNode:
        names = []
        for item in items:
            if isinstance(item, Token):
                kw = str(item).upper()
                if kw in ("BY", "DESCENDING"):
                    continue
            names.append(_get_name(item))
        return ByNode(variables=names)

    def array_stmt(self, items: list[Any]) -> ArrayNode:
        # ARRAY name[size] / name{size} / name(size) [var_list] [(init_values)]
        name = ""
        size = None
        variables: list[str] = []
        initial_values: list[Any] = []
        is_character = False
        temporary = False
        in_bounds = False
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                upper = t.upper()
                if upper == "ARRAY":
                    continue
                if not name and getattr(item, "type", "") == "NAME":
                    name = t
                    continue
                if t in ("[", "{", "("):
                    in_bounds = True
                    continue
                if t in ("]", "}", ")"):
                    in_bounds = False
                    continue
                if t == "$":
                    is_character = True
                    continue
                if in_bounds and getattr(item, "type", "") == "NUMBER":
                    size = int(float(t))
            elif isinstance(item, list):
                if item and all(isinstance(v, str) for v in item):
                    if any(v.upper() == "_TEMPORARY_" for v in item):
                        temporary = True
                    else:
                        variables = item
                elif item:
                    initial_values = item
        return ArrayNode(
            name=name,
            bounds=size,
            variables=variables,
            is_character=is_character,
            temporary=temporary,
            initial_values=initial_values,
        )

    def input_stmt(self, items: list[Any]) -> InputNode:
        """Handle INPUT statement.

        In SAS, $ marks the PREVIOUS variable as character.
        INPUT name $ salary dept $  →  name=char, salary=numeric, dept=char
        Column mode entries (NAME [$] start-end) arrive as 4-tuples.
        """
        variables = []
        is_character: dict[str, bool] = {}
        formats: dict[str, str] = {}
        col_positions: dict[str, tuple[int, int]] = {}

        # Check if last token is a standalone trailing '$'
        trailing_dollar = False
        if items and isinstance(items[-1], Token) and str(items[-1]) == "$":
            trailing_dollar = True
            items = items[:-1]

        pending_dollar = False
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t == "$":
                    pending_dollar = True
                continue
            if isinstance(item, tuple) and len(item) == 5:
                # Column-mode with format: (var_name, is_char, start, end, format_spec)
                var_name, is_char, start, end, format_spec = item
                if pending_dollar and variables:
                    is_character[variables[-1].upper()] = True
                pending_dollar = False
                variables.append(var_name)
                if is_char:
                    is_character[var_name.upper()] = True
                col_positions[var_name.upper()] = (start, end)
                if format_spec:
                    formats[var_name.upper()] = format_spec
                continue
            if isinstance(item, tuple) and len(item) == 4:
                # Column-mode: (var_name, is_char, start, end)
                var_name, is_char, start, end = item
                if pending_dollar and variables:
                    is_character[variables[-1].upper()] = True
                pending_dollar = False
                variables.append(var_name)
                if is_char:
                    is_character[var_name.upper()] = True
                col_positions[var_name.upper()] = (start, end)
                continue
            if isinstance(item, dict):
                # input_var returns dict with 'is_char', 'name', 'format', 'has_leading_dollar'
                var_name = item['name']
                if var_name:
                    # If has_leading_dollar, mark PREVIOUS variable as char
                    if item.get('has_leading_dollar') and variables:
                        is_character[variables[-1].upper()] = True
                    # $ applies to the PREVIOUS variable (pending_dollar from standalone $ token)
                    if pending_dollar and variables:
                        is_character[variables[-1].upper()] = True
                    pending_dollar = False
                    variables.append(var_name)
                    if item.get('format'):
                        formats[var_name.upper()] = item['format']
                    # If is_char is True, mark this variable as char (e.g., name :$20.)
                    if item.get('is_char'):
                        is_character[var_name.upper()] = True
            elif isinstance(item, tuple):
                # Legacy tuple handling for column-mode and input_var_charfmt
                if len(item) == 5:
                    # Column-mode with format: (var_name, is_char, start, end, format_spec)
                    var_name, is_char, start, end, format_spec = item
                    if pending_dollar and variables:
                        is_character[variables[-1].upper()] = True
                    pending_dollar = False
                    variables.append(var_name)
                    if is_char:
                        is_character[var_name.upper()] = True
                    col_positions[var_name.upper()] = (start, end)
                    if format_spec:
                        formats[var_name.upper()] = format_spec
                elif len(item) == 4:
                    # Column-mode: (var_name, is_char, start, end)
                    var_name, is_char, start, end = item
                    if pending_dollar and variables:
                        is_character[variables[-1].upper()] = True
                    pending_dollar = False
                    variables.append(var_name)
                    if is_char:
                        is_character[var_name.upper()] = True
                    col_positions[var_name.upper()] = (start, end)
                elif len(item) == 3:
                    # input_var_charfmt: (is_char, var_name, format_spec)
                    is_char, var_name, format_spec = item
                    if var_name:
                        if pending_dollar and variables:
                            is_character[variables[-1].upper()] = True
                        pending_dollar = False
                        variables.append(var_name)
                        if format_spec:
                            formats[var_name.upper()] = format_spec
                        if is_char:
                            is_character[var_name.upper()] = True

        # Apply trailing $ to last variable
        if trailing_dollar and variables:
            is_character[variables[-1].upper()] = True
        # Or apply pending $ (from last input_var having $) to previous variable
        elif pending_dollar and variables:
            is_character[variables[-1].upper()] = True

        return InputNode(variables=variables, is_character=is_character,
                         formats=formats, col_positions=col_positions)

    def input_var_colrange(self, items: list[Any]) -> tuple[str, bool, int, int]:
        """Column-mode input: NAME [$] start-end."""
        name = ""
        is_char = False
        nums: list[int] = []
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t == "$":
                    is_char = True
                elif t == "-":
                    continue
                elif t.replace(".", "").isdigit():
                    nums.append(int(float(t)))
                elif not name:
                    name = t.upper()
        start = nums[0] if nums else 1
        end = nums[1] if len(nums) > 1 else start
        return (name, is_char, start, end)

    def input_var_colsingle(self, items: list[Any]) -> tuple[str, bool, int, int]:
        """Column-mode single position: NAME [$] pos (reads single character)."""
        name = ""
        is_char = False
        pos = 1
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t == "$":
                    is_char = True
                elif t.replace(".", "").isdigit():
                    pos = int(float(t))
                elif not name:
                    name = t.upper()
        return (name, is_char, pos, pos)

    def input_var_colrange_fmt(self, items: list[Any]) -> tuple[str, bool, int, int, str]:
        """Column-mode with format: NAME format start-end."""
        name = ""
        format_spec = ""
        nums: list[int] = []
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t == "-":
                    continue
                elif t.replace(".", "").isdigit():
                    nums.append(int(float(t)))
                elif not name:
                    name = t.upper()
            elif isinstance(item, str):
                # Format spec from input_format rule
                format_spec = item
        start = nums[0] if nums else 1
        end = nums[1] if len(nums) > 1 else start
        # Determine if char from format
        is_char = format_spec.startswith("$") if format_spec else False
        return (name, is_char, start, end, format_spec)

    def input_var_charfmt(self, items: list[Any]) -> tuple[bool, str, str]:
        """Formatted char input: NAME $ w. — treated as character marker."""
        name = ""
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t in ("$", ".") or t.replace(".", "").isdigit():
                    continue
                if not name:
                    name = t.upper()
        # Return same shape as input_var with explicit char format
        return (False, name, "$")

    def input_var(self, items: list[Any]) -> dict[str, Any]:
        """Handle a single input variable: [$] NAME [: format].

        Returns dict with keys:
        - 'is_char': bool - whether variable is character type
        - 'name': str - variable name
        - 'format': str - format specification
        - 'has_leading_dollar': bool - whether $ appeared before NAME

        When $ appears BEFORE the NAME (e.g., "$ code" in "name $ code $"),
        the $ is a modifier for the PREVIOUS variable, indicated by has_leading_dollar=True.
        """
        is_char = False
        name = ""
        format_spec = ""
        has_leading_dollar = False

        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t == "$":
                    if not name:
                        # $ appears before NAME (e.g., "$ code")
                        # This $ modifies the previous variable
                        has_leading_dollar = True
                    else:
                        # $ appears after NAME (e.g., "name $")
                        is_char = True
                elif t == ":":
                    # Format follows, handled by input_format rule
                    pass
                else:
                    name = t.upper()
            elif isinstance(item, str):
                # This is the format_spec from input_format rule
                format_spec = item
                # Check if format starts with $ (character format like :$20.)
                if format_spec.startswith("$"):
                    is_char = True

        return {
            'is_char': is_char,
            'name': name,
            'format': format_spec,
            'has_leading_dollar': has_leading_dollar
        }

    def input_format(self, items: list[Any]) -> str:
        """Handle input format specification: [$] (NAME|NUMBER) [. (NAME|NUMBER)]

        Returns format string like "$200." or "E8601DA."
        """
        format_parts = []
        for item in items:
            if isinstance(item, Token):
                format_parts.append(str(item))
        return "".join(format_parts).upper()

    def infile_stmt(self, items: list[Any]) -> InfileNode:
        """Handle INFILE statement.

        INFILE datalines DLM='|' DSD TRUNCOVER;
        """
        source = ""
        options: dict[str, Any] = {}
        source_seen = False

        for item in items:
            if isinstance(item, Token):
                text = str(item)
                if text.upper() == "INFILE":
                    continue
                if not source_seen:
                    source = _clean_token_value(item)
                    if getattr(item, "type", "") == "NAME":
                        source = str(source).upper()
                    source_seen = True
                continue
            if isinstance(item, str) and not source_seen:
                source = _clean_token_value(item)
                source_seen = True
                continue
            if isinstance(item, tuple):
                opt_name, opt_value = item
                options[opt_name.upper()] = opt_value

        return InfileNode(source=source, options=options)

    def infile_option(self, items: list[Any]) -> tuple[str, Any]:
        """Handle INFILE option: NAME [= value]."""
        opt_name = ""
        opt_value = True  # Flag option (no value)

        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if not opt_name:
                    opt_name = t
                else:
                    # This is the value
                    opt_value = t
            elif isinstance(item, str):
                opt_value = item
            elif isinstance(item, (int, float)):
                opt_value = item

        return (opt_name, opt_value)

    def dataset_ref(self, items: list[Any]) -> DatasetRefNode:
        name_node = items[0] if items else VariableNode(name="")
        name = _get_text(name_node)
        # Collect dataset options from remaining items (skip name and paren tokens)
        options: list[dict] = []
        for item in items[1:]:
            if isinstance(item, dict):
                options.append(item)
            elif isinstance(item, list):
                for sub in item:
                    if isinstance(sub, dict):
                        options.append(sub)
        if "." in name:
            parts = name.split(".", 1)
            return DatasetRefNode(name=parts[1].upper(), libref=parts[0].upper(), options=options)
        return DatasetRefNode(name=name.upper(), options=options)

    def dataset_prefix_ref(self, items: list[Any]) -> DatasetRefNode:
        """Dataset name prefix list such as SET ROW: or SET LIB.CYCLE:."""
        name_node = next(
            (item for item in items if isinstance(item, VariableNode)),
            VariableNode(name=""),
        )
        name = name_node.name
        if "." in name:
            libref, member = name.split(".", 1)
            return DatasetRefNode(
                name=f"{member.upper()}:",
                libref=libref.upper(),
            )
        return DatasetRefNode(name=f"{name.upper()}:")

    def assign_stmt(self, items: list[Any]) -> AssignNode:
        # With keep_all_tokens: [NAME, '=', expr]
        target = _get_name(items[0])
        expr = items[2] if len(items) > 2 else items[1] if len(items) > 1 else None
        return AssignNode(target=target, expr=expr)

    def arr_assign_stmt(self, items: list[Any]) -> Any:
        """arr[index] / arr{index} / arr(index) = expr;"""
        from saslite.ast.data_step import ArrayAssignNode
        name = ""
        exprs: list[Any] = []
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t in ("[", "]", "{", "}", "(", ")", "="):
                    continue
                if not name:
                    name = t.upper()
            elif item is not None:
                exprs.append(item)
        index = exprs[0] if exprs else None
        expr = exprs[1] if len(exprs) > 1 else None
        return ArrayAssignNode(array_name=name, index=index, expr=expr)

    def sum_stmt(self, items: list[Any]) -> Any:
        """SAS sum statement: var + expr; (implicit retain, missing → 0)."""
        from saslite.ast.data_step import SumStatementNode
        name = ""
        expr = None
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t == "+":
                    continue
                if not name:
                    name = t.upper()
            elif item is not None:
                expr = item
        return SumStatementNode(target=name, expr=expr)

    def select_when_block(self, items: list[Any]) -> IfNode:
        """SELECT (expr); WHEN (v) stmt; ... OTHERWISE stmt; END;
        Lowered into a chain of IF/ELSE nodes."""
        select_expr = None
        whens: list[tuple[list, Any]] = []
        otherwise = None
        for item in items:
            if isinstance(item, Token):
                continue
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], list):
                whens.append(item)
            elif isinstance(item, dict) and "otherwise" in item:
                otherwise = item["otherwise"]
            elif select_expr is None and not whens:
                select_expr = item

        # Build nested IF/ELSE from the last WHEN backwards
        node: Any = otherwise
        for values, stmt in reversed(whens):
            conds = []
            for v in values:
                if select_expr is not None:
                    conds.append(BinaryOpNode(op="=", left=select_expr, right=v))
                else:
                    conds.append(v)
            cond = conds[0]
            for extra in conds[1:]:
                cond = BinaryOpNode(op="OR", left=cond, right=extra)
            node = IfNode(condition=cond, then_stmt=stmt, else_stmt=node)
        return node if isinstance(node, IfNode) else IfNode(
            condition=LiteralNode(value=1, literal_type="number"), then_stmt=node)

    def when_clause(self, items: list[Any]) -> tuple[list, Any]:
        values: list = []
        stmt = None
        for item in items:
            if isinstance(item, Token):
                continue
            if isinstance(item, list):
                values = item
            else:
                stmt = item
        return (values, stmt)

    def otherwise_clause(self, items: list[Any]) -> dict[str, Any]:
        stmt = None
        for item in items:
            if not isinstance(item, Token):
                stmt = item
        return {"otherwise": stmt}

    def in_subquery(self, items: list[Any]) -> Any:
        """expr IN (SELECT ...) — represented as a special function call."""
        from saslite.ast.sql import SelectNode
        expr = None
        sel = None
        for item in items:
            if isinstance(item, SelectNode):
                sel = item
            elif not isinstance(item, Token) and expr is None:
                expr = item
        return FunctionCallNode(name="_IN_SUBQUERY_",
                                args=[expr, ScalarSubqueryNode(select_node=sel)])

    def not_in_subquery(self, items: list[Any]) -> UnaryOpNode:
        return UnaryOpNode(op="NOT", operand=self.in_subquery(items))

    def delete_stmt(self, items: list[Any]) -> DeleteNode:
        return DeleteNode()

    def stop_stmt(self, items: list[Any]) -> StopNode:
        return StopNode()

    def if_stmt(self, items: list[Any]) -> IfNode:
        non_tok = _non_tokens(items)
        condition = non_tok[0] if non_tok else None
        then_stmt = non_tok[1] if len(non_tok) > 1 else None
        else_stmt = non_tok[2] if len(non_tok) > 2 else None
        return IfNode(condition=condition, then_stmt=then_stmt, else_stmt=else_stmt)

    def if_subsetting(self, items: list[Any]) -> IfNode:
        """Handle standalone IF expr; — SAS subsetting IF."""
        non_tok = _non_tokens(items)
        condition = non_tok[0] if non_tok else None
        return IfNode(condition=condition, then_stmt=None, else_stmt=None)

    def do_over_block(self, items: list[Any]) -> DoNode:
        """Lower implicit-array iteration to indexed array access."""
        from saslite.ast.data_step import ArrayAssignNode
        name = next(str(item).upper() for item in items
                    if isinstance(item, Token) and item.type == "NAME")
        index = VariableNode(name="_I_")

        def lower(value: Any) -> Any:
            if isinstance(value, VariableNode) and value.name.upper() == name:
                return ArrayRefNode(name=name, index=index, span=value.span)
            if isinstance(value, AssignNode) and value.target.upper() == name:
                return ArrayAssignNode(array_name=name, index=index,
                                       expr=lower(value.expr), span=value.span)
            if isinstance(value, Node):
                return replace(value, **{f.name: lower(getattr(value, f.name))
                                         for f in fields(value) if f.name != "span"})
            if isinstance(value, list):
                return [lower(item) for item in value]
            return value

        return DoNode(var="_I_", start=LiteralNode(value=1, literal_type="number"),
                      end=FunctionCallNode(name="DIM", args=[VariableNode(name=name)]),
                      body=[lower(item) for item in items if isinstance(item, Node)])

    def do_block(self, items: list[Any]) -> DoNode:
        # Parse iterative/while/until/simple DO blocks
        # Filter out keyword/punctuation tokens from body
        skip_keywords = {"DO", "END", "TO", "BY", "WHILE", "UNTIL", ";", "(", ")"}

        do = DoNode()

        # Find TO keyword for iterative DO
        to_idx = None
        for i, item in enumerate(items):
            if isinstance(item, Token) and str(item).upper() == "TO":
                to_idx = i
                break

        if to_idx is not None:
            # Iterative DO: DO var = start TO end [BY by]
            # items: [DO, var, =, start, TO, end, (; | BY, by, ;), body..., END, ;]
            do.var = _get_name(items[1])
            do.start = items[3]  # start expr
            do.end = items[to_idx + 1]  # end expr

            # Find BY
            for j in range(to_idx + 2, len(items)):
                if isinstance(items[j], Token) and str(items[j]).upper() == "BY":
                    if j + 1 < len(items):
                        do.by = items[j + 1]
                    break

            # Body: everything after the header that isn't a keyword/token/semicolon
            body = []
            for s in items:
                if s is None or isinstance(s, Token):
                    continue
                if isinstance(s, str) and s.upper() in skip_keywords:
                    continue
                body.append(s)
            do.body = body
        else:
            # Check for WHILE/UNTIL — with keep_all_tokens the grammar yields
            # WHILE/UNTIL token, then '(' token, then the condition expr node.
            # Take the FIRST non-Token item after the keyword as the condition
            # (not items[i+1], which is the '(' token).
            while_cond = None
            until_cond = None
            for i, item in enumerate(items):
                if isinstance(item, Token):
                    keyword = str(item).upper()
                    if keyword in ("WHILE", "UNTIL"):
                        cond = None
                        for j in range(i + 1, len(items)):
                            if not isinstance(items[j], Token):
                                cond = items[j]
                                break
                        if keyword == "WHILE":
                            while_cond = cond
                        else:
                            until_cond = cond

            do.while_cond = while_cond
            do.until_cond = until_cond

            # Body for simple/while/until DO — exclude the condition node itself
            # (use identity comparison so an equal-valued body stmt is not dropped)
            body = []
            for s in items:
                if s is None or isinstance(s, Token):
                    continue
                if isinstance(s, str) and s.upper() in skip_keywords:
                    continue
                if s is while_cond or s is until_cond:
                    continue
                body.append(s)
            do.body = body

        return do

    def do_value_list(self, items: list[Any]) -> DoNode:
        """Handle ``DO var = value1, value2, ...;`` loops."""
        variable = ""
        values: list[Any] = []
        body: list[Any] = []
        in_body = False

        for item in items:
            if isinstance(item, Token):
                text = str(item)
                upper = text.upper()
                if not variable and upper not in {"DO", "=", ",", ";", "END"}:
                    variable = text
                elif text == ";" and values and not in_body:
                    in_body = True
                continue
            if item is None:
                continue
            if in_body:
                body.append(item)
            else:
                values.append(item)

        return DoNode(var=variable, values=values, body=body)

    def output_stmt(self, items: list[Any]) -> OutputNode:
        # Filter out the OUTPUT keyword token, only keep the dataset name if provided
        non_tok = _non_tokens(items)
        target = _get_text(non_tok[0]) if non_tok else ""
        return OutputNode(target=target)

    def delete_stmt(self, items: list[Any]) -> DeleteNode:
        return DeleteNode()

    def stop_stmt(self, items: list[Any]) -> StopNode:
        return StopNode()

    def abort_cancel_stmt(self, items: list[Any]) -> AbortCancelNode:
        return AbortCancelNode()

    def retain_stmt(self, items: list[Any]) -> RetainNode:
        items_list = _non_tokens(items)
        result_items = []
        for item in items_list:
            if isinstance(item, list):
                result_items.extend(item)
            elif isinstance(item, tuple):
                result_items.append(item)
            elif isinstance(item, VariableNode):
                result_items.append((item.name, None))
            elif isinstance(item, str):
                result_items.append((item, None))
        return RetainNode(items=result_items)

    def retain_item(
        self,
        items: list[Any],
    ) -> tuple[str, Any | None] | list[tuple[str, Any | None]]:
        name = _get_name(items[0])
        non_tokens = _non_tokens(items)
        value = non_tokens[1] if len(non_tokens) > 1 else None
        has_equals = any(
            isinstance(item, Token) and str(item) == "=" for item in items
        )
        # Earley's resolution of ``retain first second third`` can group the
        # first two bare names as ``NAME expr``.  A bare variable name is not
        # an initial value in SAS; split that ambiguous form back into two
        # retained variables.  ``retain first=second`` remains explicit.
        if isinstance(value, VariableNode) and not has_equals:
            return [(name, None), (value.name, None)]
        return (name, value)

    def where_stmt(self, items: list[Any]) -> WhereNode:
        non_tok = _non_tokens(items)
        return WhereNode(condition=non_tok[0] if non_tok else None)

    def keep_stmt(self, items: list[Any]) -> KeepNode:
        non_tok = _non_tokens(items)
        names = non_tok[0] if non_tok else []
        return KeepNode(variables=names if isinstance(names, list) else [names])

    def drop_stmt(self, items: list[Any]) -> DropNode:
        non_tok = _non_tokens(items)
        names = non_tok[0] if non_tok else []
        return DropNode(variables=names if isinstance(names, list) else [names])

    def rename_stmt(self, items: list[Any]) -> RenameNode:
        mapping = {}
        for item in items:
            if isinstance(item, tuple) and len(item) == 2:
                mapping[item[0]] = item[1]
        return RenameNode(mapping=mapping)

    def rename_pair(self, items: list[Any]) -> tuple[str, str]:
        return (_get_name(items[0]), _get_name(items[2]))

    def format_stmt(self, items: list[Any]) -> FormatNode:
        result_items = []
        for item in items:
            if isinstance(item, list):
                result_items.extend(t for t in item if isinstance(t, tuple))
            elif isinstance(item, tuple):
                result_items.append(item)
        return FormatNode(items=result_items)

    def format_reset_stmt(self, items: list[Any]) -> FormatResetNode:
        return FormatResetNode()

    def informat_reset_stmt(self, items: list[Any]) -> InformatResetNode:
        return InformatResetNode()

    def format_group(self, items: list[Any]) -> list[tuple[str, str]]:
        names: list[str] = []
        fmt = ""
        for item in items:
            if isinstance(item, Token):
                names.append(_get_name(item))
            elif isinstance(item, str):
                if item.endswith(".") or item.startswith("$") or item.replace(".", "", 1).isdigit():
                    fmt = item
                else:
                    names.append(item)
        return [(name, fmt) for name in names if fmt]

    def format_item(self, items: list[Any]) -> tuple[str, str]:
        var_name = _get_name(items[0])
        fmt_name = _get_name(items[1])
        # Reconstruct format string: NAME + optional .NUMBER parts
        fmt_parts = [fmt_name]
        for item in items[2:]:
            if isinstance(item, Token):
                t = str(item)
                if t == ".":
                    fmt_parts.append(".")
                elif t.replace(".", "").isdigit():
                    fmt_parts.append(t)
            elif isinstance(item, list):
                for sub in item:
                    if isinstance(sub, Token):
                        t = str(sub)
                        if t == ".":
                            fmt_parts.append(".")
                        elif t.replace(".", "").isdigit():
                            fmt_parts.append(t)
                    elif isinstance(sub, (int, float)):
                        fmt_parts.append(str(sub))
        fmt_str = "".join(fmt_parts)
        # Ensure format ends with dot (SAS convention)
        if not fmt_str.endswith("."):
            fmt_str += "."
        return (var_name, fmt_str)

    def label_stmt(self, items: list[Any]) -> LabelNode:
        result_items = []
        for item in items:
            if isinstance(item, tuple):
                result_items.append(item)
        return LabelNode(items=result_items)

    def label_item(self, items: list[Any]) -> tuple[str, str]:
        filtered = [
            item for item in items
            if not (isinstance(item, Token) and str(item) in ("=", ";"))
        ]
        name = _get_name(filtered[0]) if filtered else ""
        label = _get_text(filtered[1]) if len(filtered) > 1 else ""
        if (label.startswith("'") and label.endswith("'")) or (
            label.startswith('"') and label.endswith('"')
        ):
            label = label[1:-1]
        return (name, label)

    # ── PROC SQL ────────────────────────────────────

    def set_op_stmt(self, items: list[Any]) -> SetOperationNode:
        """Build a left-associative chain of set operations."""
        non_tok = _non_tokens(items)
        if not non_tok:
            return SetOperationNode()
        # non_tok = [select_stmt, (op_str, select_stmt), (op_str, select_stmt), ...]
        # But set_op returns a tuple (op, all), so it's actually:
        # [select, (op, all, select), (op, all, select), ...]
        # Let me handle both patterns
        result = non_tok[0]
        i = 1
        while i < len(non_tok):
            item = non_tok[i]
            if isinstance(item, tuple) and len(item) == 2:
                op, all_flag = item
                right = non_tok[i + 1] if i + 1 < len(non_tok) else None
                result = SetOperationNode(op=op, left=result, right=right, all=all_flag)
                i += 2
            elif isinstance(item, str):
                op = item
                all_flag = False
                right = non_tok[i + 1] if i + 1 < len(non_tok) else None
                result = SetOperationNode(op=op, left=result, right=right, all=all_flag)
                i += 2
            else:
                i += 1
        return result

    def union(self, items: list[Any]) -> tuple[str, bool]:
        return ("UNION", False)

    def union_all(self, items: list[Any]) -> tuple[str, bool]:
        return ("UNION", True)

    def intersect(self, items: list[Any]) -> tuple[str, bool]:
        return ("INTERSECT", False)

    def intersect_all(self, items: list[Any]) -> tuple[str, bool]:
        return ("INTERSECT", True)

    def except_op(self, items: list[Any]) -> tuple[str, bool]:
        return ("EXCEPT", False)

    def except_all(self, items: list[Any]) -> tuple[str, bool]:
        return ("EXCEPT", True)

    def proc_sql(self, items: list[Any]) -> ProcSqlNode:
        stmts = []
        options: dict[str, Any] = {}
        for item in _non_tokens(items):
            if isinstance(item, dict):
                options.update(item)
            elif item is not None:
                stmts.append(item)
        node = ProcSqlNode(statements=stmts)
        node.options = options
        return node

    def sql_opt(self, items: list[Any]) -> dict[str, Any]:
        for t in items:
            if isinstance(t, Token):
                return {str(t).upper(): True}
        return {}

    def sql_outobs_opt(self, items: list[Any]) -> dict[str, Any]:
        value = float(str(items[-1]))
        if not value.is_integer() or value < 0:
            raise ValueError("PROC SQL OUTOBS= requires a non-negative integer")
        return {"OUTOBS": int(value)}

    def into_clause(self, items: list[Any]) -> dict[str, Any]:
        targets: list[tuple[str, bool, str | None]] = []
        rowwise = False
        open_range = ""
        for item in items:
            if isinstance(item, tuple):
                targets.append(item)
            elif isinstance(item, list):
                targets.extend(item)
                rowwise = True
            elif isinstance(item, dict) and "_INTO_OPEN_RANGE" in item:
                open_range = item["_INTO_OPEN_RANGE"]
                rowwise = True
        return {
            "_INTO": [name for name, _trimmed, _separator in targets],
            "_INTO_TRIMMED": [trimmed for _name, trimmed, _separator in targets],
            "_INTO_SEPARATORS": [
                separator for _name, _trimmed, separator in targets
            ],
            "_INTO_ROWWISE": rowwise,
            "_INTO_OPEN_RANGE": open_range,
        }

    def into_var(self, items: list[Any]) -> tuple[str, bool, str | None]:
        for t in items:
            if isinstance(t, Token) and str(t) != ":":
                return str(t).upper(), False, None
        return "", False, None

    def into_var_range(
        self, items: list[Any]
    ) -> list[tuple[str, bool, str | None]]:
        names = [
            str(item) for item in items
            if isinstance(item, Token) and str(item) not in (":", "-")
        ]
        if len(names) != 2:
            expanded = names
        else:
            left_match = re.fullmatch(r"(.*?)(\d+)", names[0])
            right_match = re.fullmatch(r"(.*?)(\d+)", names[1])
            if (
                left_match is None
                or right_match is None
                or left_match.group(1).upper() != right_match.group(1).upper()
            ):
                expanded = names
            else:
                start = int(left_match.group(2))
                end = int(right_match.group(2))
                step = 1 if end >= start else -1
                expanded = [
                    f"{left_match.group(1)}{number}"
                    for number in range(start, end + step, step)
                ]
        return [(name.upper(), False, None) for name in expanded]

    def into_var_open_range(self, items: list[Any]) -> dict[str, str]:
        name = next(
            (
                str(item).upper()
                for item in items
                if isinstance(item, Token) and str(item) not in (":", "-")
            ),
            "",
        )
        return {"_INTO_OPEN_RANGE": name}

    def into_var_trimmed(self, items: list[Any]) -> tuple[str, bool, str | None]:
        for t in items:
            if isinstance(t, Token) and str(t) != ":":
                return str(t).upper(), True, None
        return "", True, None

    def into_var_separated(self, items: list[Any]) -> tuple[str, bool, str | None]:
        tokens = [item for item in items if isinstance(item, Token)]
        name_token = next((token for token in tokens if token.type == "NAME"), None)
        name = str(name_token).upper() if name_token is not None else ""
        separator = ""
        string_token = next(
            (token for token in tokens if token.type == "STRING"),
            None,
        )
        if string_token is not None:
            raw = str(string_token)
            separator = raw[1:-1] if len(raw) >= 2 else raw
        return name, False, separator

    def select_stmt(self, items: list[Any]) -> SelectNode:
        sel = SelectNode()
        non_tok = _non_tokens(items)
        # Check for DISTINCT token
        has_distinct = any(isinstance(i, Token) and str(i).upper() == "DISTINCT" for i in items)
        sel.distinct = has_distinct

        # Track clause order to distinguish WHERE from HAVING
        # Grammar order: columns, from, where, group_by, having, order_by
        where_assigned = False
        for item in non_tok:
            if isinstance(item, dict) and "_INTO" in item:
                sel.into_vars = item["_INTO"]
                sel.into_trimmed = item["_INTO_TRIMMED"]
                sel.into_separators = item["_INTO_SEPARATORS"]
                sel.into_rowwise = item.get("_INTO_ROWWISE", False)
                sel.into_open_range = item.get("_INTO_OPEN_RANGE", "")
            elif isinstance(item, list) and item:
                if isinstance(item[0], SelectColumnNode):
                    sel.columns = item
                elif isinstance(item[0], (FromTableNode, JoinNode)):
                    sel.from_clause = item
                elif isinstance(item[0], OrderItemNode):
                    sel.order_by = item
                elif isinstance(item[0], (VariableNode, BinaryOpNode, FunctionCallNode, LiteralNode, CaseNode, CalculatedNode)):
                    sel.group_by = item
                    # After group_by, next WhereNode is HAVING
                    where_assigned = True
            elif isinstance(item, WhereNode):
                if not where_assigned:
                    sel.where_clause = item
                    where_assigned = True
                else:
                    sel.having_clause = item
        return sel

    def where_clause(self, items: list[Any]) -> WhereNode:
        non_tok = _non_tokens(items)
        return WhereNode(condition=non_tok[0] if non_tok else None)

    def group_by_clause(self, items: list[Any]) -> list[Any]:
        return _non_tokens(items)

    def having_clause(self, items: list[Any]) -> WhereNode:
        non_tok = _non_tokens(items)
        return WhereNode(condition=non_tok[0] if non_tok else None)

    def order_by_clause(self, items: list[Any]) -> list[Any]:
        return [item for item in _non_tokens(items) if isinstance(item, OrderItemNode)]

    def select_list(self, items: list[Any]) -> list[SelectColumnNode]:
        return [item for item in items if isinstance(item, SelectColumnNode)]

    def select_aliased(self, items: list[Any]) -> SelectColumnNode:
        # With keep_all_tokens: [expr, AS, NAME, col_attr*, ...]
        expr = items[0]
        alias = ""
        col_length = None
        col_format = ""
        col_label = ""
        for item in items[1:]:
            if isinstance(item, Token):
                if str(item).upper() == "AS":
                    continue
                if not alias:
                    alias = _get_name(item)
            elif isinstance(item, tuple) and len(item) == 2:
                key, val = item
                key_u = key.upper() if isinstance(key, str) else ""
                if key_u == "LENGTH":
                    col_length = int(val) if val else None
                elif key_u == "FORMAT":
                    col_format = str(val)
                elif key_u == "LABEL":
                    col_label = str(val)
            elif isinstance(item, str):
                if not alias:
                    alias = item
        return SelectColumnNode(expr=expr, alias=alias, col_length=col_length, col_format=col_format, col_label=col_label)

    def select_star(self, items: list[Any]) -> SelectColumnNode:
        return SelectColumnNode(expr=VariableNode(name="*"), alias="")

    def select_qualified_star(self, items: list[Any]) -> SelectColumnNode:
        qualifier = next(
            (str(item) for item in items if isinstance(item, Token) and str(item) not in (".", "*")),
            "",
        )
        return SelectColumnNode(expr=VariableNode(name=f"{qualifier}.*"), alias="")

    def col_attr(self, items: list[Any]) -> tuple[str, Any]:
        """Transform col_attr: LENGTH=40, FORMAT=date9., LABEL='foo'."""
        non_tok = _non_tokens(items)
        # First non-token should be key-value pair
        key = ""
        val = None
        for item in items:
            if isinstance(item, Token):
                t = str(item).upper()
                if t in ("=", ";"):
                    continue
                if not key and t in ("LENGTH", "FORMAT", "LABEL"):
                    key = t
                    continue
                if key and val is None:
                    val = _clean_token_value(item)
        for item in non_tok:
            if isinstance(item, str):
                val = item
            elif isinstance(item, (int, float)):
                val = item
            elif item is not None:
                val = item
        if not key and non_tok:
            key = str(non_tok[0]).upper() if non_tok else ""
        return (key, val)

    def from_clause(self, items: list[Any]) -> list[Any]:
        # Flatten: table_expr returns a list, so we get nested lists
        result = []
        for item in _non_tokens(items):
            if isinstance(item, list):
                result.extend(item)
            else:
                result.append(item)
        return result

    def table_expr(self, items: list[Any]) -> list[Any]:
        """Build explicit joins and comma-separated implicit cross joins."""
        result: list[Any] = []
        for item in items:
            if isinstance(item, FromTableNode):
                if not result:
                    result.append(item)
                else:
                    result.append(JoinNode(join_type="CROSS", table=item))
            elif isinstance(item, JoinNode):
                result.append(item)
        return result

    def table_factor(self, items: list[Any]) -> Any:
        """Pass through table_factor (from_table or from_subquery)."""
        return items[0] if items else None

    def from_table(self, items: list[Any]) -> FromTableNode:
        # With keep_all_tokens: [qualified_name, (, dataset_options, ), AS?, NAME?]
        # Or: [qualified_name, AS?, NAME?]
        # Or: [qualified_name, (, dataset_options, )]
        # SAS allows: ECG1(keep=x) PDOMAIN  (options before alias)
        name_node = items[0] if items else VariableNode(name="")
        name = name_node.name if hasattr(name_node, 'name') else _get_text(name_node)
        alias = ""
        ds_options: list[Any] = []
        skip_keywords = {"AS", "ON", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS"}
        join_keywords = {"LEFT", "RIGHT", "FULL", "CROSS", "INNER"}
        found_close_paren = False
        for item in items[1:]:
            if isinstance(item, Token):
                t = str(item)
                if t == "(":
                    continue
                if t == ")":
                    found_close_paren = True
                    continue
                if t in ("=", ";", ","):
                    continue
                if t.upper() in skip_keywords:
                    # If it's a join keyword, store it for the join_clause to consume
                    if t.upper() in join_keywords:
                        SasTransformer._pending_join_type = t.upper()
                    continue
                # After close paren (or no parens), next NAME token is the alias
                if not alias:
                    alias = _get_name(item)
            elif isinstance(item, list):
                # dataset_option list from inside parens
                ds_options.extend(item)
            elif isinstance(item, dict):
                ds_options.append(item)
            elif not found_close_paren and not alias and item is not None:
                # Could be alias before options (rare but valid SAS)
                alias = _get_name(item)
            elif found_close_paren and not alias and item is not None:
                alias = _get_name(item)
        if "." in name:
            parts = name.split(".", 1)
            return FromTableNode(name=parts[1], libref=parts[0], alias=alias, ds_options=ds_options)
        return FromTableNode(name=name, alias=alias, ds_options=ds_options)

    def from_subquery(self, items: list[Any]) -> Any:
        select = None
        alias = ""
        for item in items:
            if isinstance(item, SelectNode):
                select = item
            elif isinstance(item, Token):
                text = str(item)
                if text.upper() in {"AS", "(", ")"}:
                    continue
                if not alias:
                    alias = _get_name(item)
            elif isinstance(item, str) and item.upper() != "AS":
                if not alias:
                    alias = item
        return FromTableNode(name=alias or "_SUBQUERY_", alias=alias, select=select)

    def _make_join_node(self, items: list[Any], join_type: str) -> JoinNode:
        """Create a JoinNode from join_clause items."""
        # Check for pending join type (set by from_table when it skips a join keyword)
        pending = SasTransformer._consume_pending_join_type()
        if pending and join_type == "INNER":
            join_type = pending

        non_tok = _non_tokens(items)
        table = None
        condition = None
        for item in non_tok:
            if isinstance(item, (FromTableNode,)):
                table = item
            elif item is not None and table is not None and condition is None:
                condition = item
        return JoinNode(join_type=join_type, table=table, on_condition=condition)

    def join_left(self, items: list[Any]) -> JoinNode:
        return self._make_join_node(items, "LEFT")

    def join_right(self, items: list[Any]) -> JoinNode:
        return self._make_join_node(items, "RIGHT")

    def join_full(self, items: list[Any]) -> JoinNode:
        return self._make_join_node(items, "FULL")

    def join_cross(self, items: list[Any]) -> JoinNode:
        return self._make_join_node(items, "CROSS")

    def join_inner(self, items: list[Any]) -> JoinNode:
        return self._make_join_node(items, "INNER")

    # Global storage for last join type detected from from_table
    _pending_join_type: str = ""

    @classmethod
    def _consume_pending_join_type(cls) -> str:
        jt = cls._pending_join_type
        cls._pending_join_type = ""
        return jt

    def join_type(self, items: list[Any]) -> str:
        """Unused — kept for compatibility."""
        if not items:
            return "INNER"
        return _get_text(items[0])

    def join_type(self, items: list[Any]) -> str:
        if not items:
            return "INNER"
        return _get_text(items[0])

    def order_item(self, items: list[Any]) -> OrderItemNode:
        expr = items[0] if items else None
        ascending = True
        for item in items[1:]:
            if _get_text(item).upper() == "DESC":
                ascending = False
        return OrderItemNode(expr=expr, ascending=ascending)

    def create_table_stmt(self, items: list[Any]) -> CreateTableNode:
        non_tok = _non_tokens(items)
        # non_tok should be [VariableNode(qualified_name), SelectNode]
        name_node = non_tok[0] if non_tok else VariableNode(name="")
        name = name_node.name if hasattr(name_node, 'name') else _get_text(name_node)
        select = non_tok[1] if len(non_tok) > 1 else None
        if "." in name:
            parts = name.split(".", 1)
            return CreateTableNode(name=parts[1], libref=parts[0], select=select)
        return CreateTableNode(name=name, select=select)

    def insert_col_list(self, items: list[Any]) -> list[str]:
        """Parse comma-separated column list for INSERT."""
        return [_get_name(item) for item in items if not isinstance(item, Token) or str(item) != ","]

    def insert_stmt(self, items: list[Any]) -> InsertNode:
        non_tok = _non_tokens(items)
        name_node = non_tok[0] if non_tok else VariableNode(name="")
        name = name_node.name if hasattr(name_node, 'name') else _get_text(name_node)
        libref = "WORK"
        if "." in name:
            parts = name.split(".", 1)
            name = parts[1]
            libref = parts[0]
        columns = []
        values = []
        select = None
        for item in non_tok[1:]:
            if isinstance(item, SelectNode):
                select = item
            elif isinstance(item, list):
                # Could be column list (list of strings) or expr list
                if item and all(isinstance(v, str) for v in item):
                    if not columns:
                        columns = item
                    else:
                        values = item
                else:
                    values = item
        return InsertNode(name=name, libref=libref, columns=columns, values=values, select=select)

    def update_sql_stmt(self, items: list[Any]) -> UpdateSqlNode:
        non_tok = _non_tokens(items)
        name_node = non_tok[0] if non_tok else VariableNode(name="")
        name = name_node.name if hasattr(name_node, 'name') else _get_text(name_node)
        libref = "WORK"
        if "." in name:
            parts = name.split(".", 1)
            name = parts[1]
            libref = parts[0]
        assignments = []
        where_clause = None
        for item in non_tok[1:]:
            if isinstance(item, list):
                for sub in item:
                    if isinstance(sub, AssignNode):
                        assignments.append(sub)
            elif isinstance(item, AssignNode):
                assignments.append(item)
            elif isinstance(item, WhereNode):
                where_clause = item.condition
        return UpdateSqlNode(name=name, libref=libref, assignments=assignments, where_clause=where_clause)

    def sql_assign(self, items: list[Any]) -> AssignNode:
        # items: [NAME, '=', expr] with keep_all_tokens
        target = ""
        expr = None
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t != "=":
                    target = t
            else:
                expr = item
        return AssignNode(target=target, expr=expr)

    def delete_sql_stmt(self, items: list[Any]) -> DeleteSqlNode:
        non_tok = _non_tokens(items)
        # First non-token should be the qualified_name
        name = ""
        condition = None
        for item in non_tok:
            if isinstance(item, WhereNode):
                condition = item.condition
            elif not name:
                name = _get_text(item)
        libref = "WORK"
        if "." in name:
            parts = name.split(".", 1)
            name = parts[1]
            libref = parts[0]
        return DeleteSqlNode(name=name, libref=libref, where_clause=condition)

    # ── PROC PRINT ──────────────────────────────────

    def proc_print(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        body_statements = []
        for item in _non_tokens(items):
            if isinstance(item, dict):
                options.update(item)
            elif isinstance(item, list):
                body_statements.extend(item)
            elif item is not None:
                body_statements.append(item)
        return ProcNode(proc_name="PRINT", options=options, statements=body_statements)

    def print_opt(self, items: list[Any]) -> dict[str, Any]:
        if not items:
            return {}
        key = _get_text(items[0]).upper()
        values = _non_tokens(items)
        if key == "DATA" and values:
            return {key: _get_text(values[0])}
        return {key: True}

    def proc_print_body(self, items: list[Any]) -> list[Any]:
        return [item for item in items if item is not None]

    def print_stmt(self, items: list[Any]) -> Any:
        if not items:
            return None
        first = items[0]
        if isinstance(first, Token):
            keyword = str(first).upper()
            names = items[1] if len(items) > 1 else []
            if keyword == "VAR":
                return VarListNode(variables=names)
            elif keyword == "ID":
                return ByNode(variables=names)
            elif keyword == "SUM":
                return VarListNode(variables=names)  # Simplified
            elif keyword == "BY":
                return ByNode(variables=names)
        return first

    # ── Statistical graphics ───────────────────────────────

    @staticmethod
    def _sg_value(items: list[Any]) -> Any:
        """Return a plain Python value from a graphics grammar value."""
        for item in items:
            if isinstance(item, LiteralNode):
                return item.value
            if not isinstance(item, Token):
                return item
        return _clean_token_value(items[-1]) if items else ""

    def sg_string(self, items: list[Any]) -> str:
        return str(_clean_token_value(items[-1])) if items else ""

    def sg_number(self, items: list[Any]) -> int | float:
        value = _clean_token_value(items[-1]) if items else 0
        return value if isinstance(value, (int, float)) else float(value)

    def sg_negative(self, items: list[Any]) -> int | float:
        value = self.sg_number(items)
        return -value

    def sg_name(self, items: list[Any]) -> str:
        return str(items[-1]) if items else ""

    def sg_proc_opt(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item) for item in items if isinstance(item, Token)]
        key = tokens[0].upper() if tokens else ""
        values = _non_tokens(items)
        if key in {"DATA", "DATTRMAP"} and values:
            return {"_sg_proc_option": True, key: values[0]}
        return {"_sg_proc_option": True, key: True}

    def sg_plot_kind(self, items: list[Any]) -> str:
        return str(items[0]).upper() if items else ""

    def gtl_plot_kind(self, items: list[Any]) -> str:
        return str(items[0]).upper() if items else ""

    def sg_plot_arg(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item) for item in items if isinstance(item, Token)]
        values = _non_tokens(items)
        if tokens and "=" in tokens and values:
            return {"_sg_arg": True, "name": tokens[0].upper(), "value": values[-1]}
        value = values[-1] if values else _clean_token_value(items[-1])
        return {"_sg_arg": True, "name": "", "value": value}

    def sg_attr_item(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item) for item in items if isinstance(item, Token)]
        values = _non_tokens(items)
        if tokens and "=" in tokens and values:
            return {"_sg_attr": True, "name": tokens[0].upper(), "value": values[-1]}
        value = values[-1] if values else _clean_token_value(items[-1])
        return {"_sg_attr": True, "name": "", "value": value}

    def sg_option(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item) for item in items if isinstance(item, Token)]
        key = tokens[0].upper() if tokens else ""
        values = _non_tokens(items)
        attrs = [value for value in values if isinstance(value, dict) and value.get("_sg_attr")]
        if attrs:
            named = {
                attr["name"]: attr["value"]
                for attr in attrs
                if attr.get("name")
            }
            positional = [attr["value"] for attr in attrs if not attr.get("name")]
            value: Any = named
            if positional:
                value = {**named, "_VALUES": positional}
        else:
            plain = [value for value in values if not isinstance(value, dict)]
            value = plain[-1] if plain else True
        return {"_sg_option": True, "name": key, "value": value}

    @staticmethod
    def _graphics_statement(items: list[Any], *, gtl: bool = False) -> dict[str, Any]:
        kind = next((item for item in items if isinstance(item, str)), "")
        args: dict[str, Any] = {}
        positional: list[Any] = []
        options: dict[str, Any] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("_sg_arg"):
                if item["name"]:
                    args[item["name"]] = item["value"]
                else:
                    positional.append(item["value"])
            elif item.get("_sg_option"):
                options[item["name"]] = item["value"]
        return {
            "action": "plot",
            "kind": kind,
            "args": args,
            "positional": positional,
            "options": options,
            "gtl": gtl,
        }

    def sg_plot_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self._graphics_statement(items)

    def gtl_plot_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self._graphics_statement(items, gtl=True)

    def sgplot_stmt(self, items: list[Any]) -> Any:
        return next((item for item in items if not isinstance(item, Token)), None)

    def sgpanel_stmt(self, items: list[Any]) -> Any:
        return next((item for item in items if not isinstance(item, Token)), None)

    def sg_axis_kind(self, items: list[Any]) -> str:
        return str(items[0]).upper() if items else ""

    def sg_panel_axis_kind(self, items: list[Any]) -> str:
        return str(items[0]).upper() if items else ""

    @staticmethod
    def _axis_statement(items: list[Any]) -> dict[str, Any]:
        axis = next((item for item in items if isinstance(item, str)), "")
        options = {
            item["name"]: item["value"]
            for item in items
            if isinstance(item, dict) and item.get("_sg_option")
        }
        return {"action": "axis", "axis": axis, "options": options}

    def sg_axis_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self._axis_statement(items)

    def sg_panel_axis_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self._axis_statement(items)

    def sg_panelby_stmt(self, items: list[Any]) -> dict[str, Any]:
        token_values = [str(item) for item in items if isinstance(item, Token)]
        names: list[str] = []
        for token in token_values[1:]:
            if token == "/":
                break
            if token not in {";"}:
                names.append(token)
        options = {
            item["name"]: item["value"]
            for item in items
            if isinstance(item, dict) and item.get("_sg_option")
        }
        return {"action": "panelby", "variables": names, "options": options}

    def sg_title_stmt(self, items: list[Any]) -> dict[str, Any]:
        values = _non_tokens(items)
        return {"action": "title", "text": values[-1] if values else ""}

    def sg_footnote_stmt(self, items: list[Any]) -> dict[str, Any]:
        values = _non_tokens(items)
        return {"action": "footnote", "text": values[-1] if values else ""}

    def sg_legend_stmt(self, items: list[Any]) -> dict[str, Any]:
        options = {
            item["name"]: item["value"]
            for item in items
            if isinstance(item, dict) and item.get("_sg_option")
        }
        values = [item for item in _non_tokens(items) if not isinstance(item, dict)]
        return {"action": "legend", "names": values, "options": options}

    def proc_sgplot(self, items: list[Any]) -> ProcNode:
        return self._proc_graphics("SGPLOT", items)

    def proc_sgpanel(self, items: list[Any]) -> ProcNode:
        return self._proc_graphics("SGPANEL", items)

    @staticmethod
    def _proc_graphics(name: str, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict) and item.get("_sg_proc_option"):
                options.update({key: value for key, value in item.items() if not key.startswith("_")})
            elif item is not None:
                statements.append(item)
        return ProcNode(proc_name=name, options=options, statements=statements)

    def gtl_layout_kind(self, items: list[Any]) -> str:
        return str(items[0]).upper() if items else ""

    def gtl_begingraph_stmt(self, items: list[Any]) -> dict[str, Any]:
        return {"action": "begingraph", "options": self._sg_options(items)}

    def gtl_endgraph_stmt(self, items: list[Any]) -> dict[str, Any]:
        return {"action": "endgraph"}

    def gtl_entrytitle_stmt(self, items: list[Any]) -> dict[str, Any]:
        values = _non_tokens(items)
        return {"action": "title", "text": values[-1] if values else ""}

    def gtl_entryfootnote_stmt(self, items: list[Any]) -> dict[str, Any]:
        values = _non_tokens(items)
        return {"action": "footnote", "text": values[-1] if values else ""}

    def gtl_entry_stmt(self, items: list[Any]) -> dict[str, Any]:
        values = [item for item in _non_tokens(items) if not isinstance(item, dict)]
        return {
            "action": "entry",
            "text": values[-1] if values else "",
            "options": self._sg_options(items),
        }

    @staticmethod
    def _sg_options(items: list[Any]) -> dict[str, Any]:
        return {
            item["name"]: item["value"]
            for item in items
            if isinstance(item, dict) and item.get("_sg_option")
        }

    def gtl_layout_stmt(self, items: list[Any]) -> dict[str, Any]:
        kind = next(
            (item for item in items if isinstance(item, str) and not isinstance(item, Token)),
            "OVERLAY",
        )
        return {"action": "layout", "kind": kind, "options": self._sg_options(items)}

    def gtl_endlayout_stmt(self, items: list[Any]) -> dict[str, Any]:
        return {"action": "endlayout"}

    def gtl_stmt(self, items: list[Any]) -> Any:
        return next((item for item in items if not isinstance(item, Token)), None)

    def gtl_define(self, items: list[Any]) -> dict[str, Any]:
        name = ""
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, VariableNode) and not name:
                name = item.name
            elif item is not None:
                statements.append(item)
        return {"action": "define_statgraph", "name": name, "statements": statements}

    def proc_template(self, items: list[Any]) -> ProcNode:
        definitions = [
            item for item in _non_tokens(items)
            if isinstance(item, dict) and item.get("action") == "define_statgraph"
        ]
        return ProcNode(proc_name="TEMPLATE", statements=definitions)

    # ── PROC SGRENDER ────────────────────────────────

    def proc_sgrender(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict) and "action" not in item:
                options.update(item)
            elif isinstance(item, dict):
                statements.append(item)
        return ProcNode(proc_name="SGRENDER", options=options, statements=statements)

    def sgrender_opt(self, items: list[Any]) -> dict[str, Any]:
        if not items:
            return {}
        key = _get_text(items[0]).upper()
        values = _non_tokens(items)
        if values:
            return {key: _get_text(values[0])}
        return {key: True}

    def sgrender_stmt(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item) for item in items if isinstance(item, Token)]
        name = next(
            (token for token in tokens if token.upper() not in {"DYNAMIC", "=", ";"} and not token.startswith(("'", '"'))),
            "",
        )
        value = next(
            (token[1:-1] for token in tokens if token.startswith(("'", '"'))),
            "",
        )
        return {"action": "dynamic", "name": name.upper(), "value": value}

    # ── PROC SORT ───────────────────────────────────

    def proc_sort(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        by_vars = []
        ascending = []
        where_statements = []
        for item in _non_tokens(items):
            if isinstance(item, tuple) and len(item) == 3:
                by_vars, ascending, where_statements = item
            elif isinstance(item, ByNode):
                by_vars = item.variables
            elif isinstance(item, dict):
                options.update(item)
        if ascending:
            options["_ascending"] = ascending
        return ProcNode(
            proc_name="SORT",
            options=options,
            statements=[*where_statements, ByNode(variables=by_vars)],
        )

    def sort_options(self, items: list[Any]) -> dict[str, Any]:
        result = {}
        for item in items:
            if isinstance(item, dict):
                result.update(item)
        return result

    def sort_opt(self, items: list[Any]) -> dict[str, Any]:
        if not items:
            return {}
        key_token = items[0]
        key = _get_text(key_token).upper()
        if key in ("DATA", "OUT", "DUPOUT"):
            val_items = _non_tokens(items)
            if val_items:
                val = val_items[0]
                return {key: val}
        return {key: True}

    def sort_body(
        self,
        items: list[Any],
    ) -> tuple[list[str], list[bool], list[WhereNode]]:
        # Filter out keyword tokens (BY, ;) but track DESCENDING
        names = []
        ascending = []
        where_statements = []
        is_next_descending = False
        for item in items:
            if item is None:
                continue
            if isinstance(item, WhereNode):
                where_statements.append(item)
                continue
            if isinstance(item, Token):
                keyword = str(item).upper()
                if keyword == "BY" or keyword == ";":
                    continue
                if keyword == "DESCENDING":
                    is_next_descending = True
                    continue
                # NAME token
                names.append(_get_name(item))
                ascending.append(not is_next_descending)
                is_next_descending = False
            else:
                names.append(_get_name(item))
                ascending.append(not is_next_descending)
                is_next_descending = False
        return (names, ascending, where_statements)

    # ── PROC CONTENTS ───────────────────────────────

    def proc_contents(self, items: list[Any]) -> ProcNode:
        options = {}
        for item in _non_tokens(items):
            if isinstance(item, dict):
                options.update(item)
        return ProcNode(proc_name="CONTENTS", options=options)

    def contents_options(self, items: list[Any]) -> dict[str, Any]:
        result = {}
        for item in items:
            if isinstance(item, dict):
                result.update(item)
        return result

    def contents_opt(self, items: list[Any]) -> dict[str, Any]:
        if not items:
            return {}
        key = _get_text(items[0]).upper()
        if key in ("DATA", "OUT"):
            val_items = _non_tokens(items)
            if val_items:
                val = val_items[0]
                if hasattr(val, 'name'):
                    return {key: val.name}
                return {key: _get_text(val)}
        return {key: True}

    # ── PROC MEANS ──────────────────────────────────

    def proc_means(self, items: list[Any]) -> ProcNode:
        options = {}
        body = []
        for item in _non_tokens(items):
            if isinstance(item, dict):
                if "action" in item:
                    body.append(item)
                else:
                    options.update(item)
            elif isinstance(item, list):
                body.extend(item)
            elif item is not None:
                body.append(item)
        return ProcNode(proc_name="MEANS", options=options, statements=body)

    def means_options(self, items: list[Any]) -> dict[str, Any]:
        result = {}
        for item in items:
            if isinstance(item, dict):
                result.update(item)
        return result

    def means_opt(self, items: list[Any]) -> dict[str, Any]:
        if not items:
            return {}
        key = _get_text(items[0]).upper()
        val_items = _non_tokens(items)
        if key in ("DATA", "OUT"):
            if val_items:
                val = val_items[0]
                if hasattr(val, 'name'):
                    return {key: val.name}
                return {key: _get_text(val)}
        if key == "MAXDEC" and val_items:
            return {key: int(_get_text(val_items[0]))}
        return {key: True}

    def stat_name(self, items: list[Any]) -> str:
        return _get_text(items[0]).upper() if items else ""

    def means_body(self, items: list[Any]) -> list[Any]:
        return [item for item in items if item is not None]

    def means_stmt(self, items: list[Any]) -> Any:
        if not items:
            return None
        first = items[0]
        if isinstance(first, Token):
            keyword = str(first).upper()
            names = items[1] if len(items) > 1 else []
            if keyword == "VAR":
                return VarListNode(variables=names if isinstance(names, list) else [names])
            elif keyword == "CLASS":
                return ClassNode(variables=names if isinstance(names, list) else [names])
        return first

    # ── PROC FREQ ───────────────────────────────────

    def proc_freq(self, items: list[Any]) -> ProcNode:
        options = {}
        body = []
        for item in _non_tokens(items):
            if isinstance(item, dict):
                options.update(item)
            elif isinstance(item, list):
                body.extend(item)
            elif item is not None:
                body.append(item)
        return ProcNode(proc_name="FREQ", options=options, statements=body)

    def freq_options(self, items: list[Any]) -> dict[str, Any]:
        """Merge multiple freq_opt results into a single dict."""
        result = {}
        for item in items:
            if isinstance(item, dict):
                result.update(item)
            elif isinstance(item, list):
                for sub in item:
                    if isinstance(sub, dict):
                        result.update(sub)
        return result

    def freq_opt_data(self, items: list[Any]) -> dict[str, Any]:
        """Handle DATA= option for PROC FREQ."""
        val_items = _non_tokens(items)
        if val_items:
            val = val_items[0]
            if isinstance(val, DatasetRefNode):
                return {"DATA": val}
            if hasattr(val, 'name'):
                return {"DATA": val.name}
            return {"DATA": _get_text(val)}
        return {}

    def freq_opt_out(self, items: list[Any]) -> dict[str, Any]:
        """Handle OUT= on an individual PROC FREQ table specification."""
        val_items = _non_tokens(items)
        if val_items:
            value = val_items[0]
            if isinstance(value, DatasetRefNode):
                return {"OUT": value}
            if hasattr(value, "name"):
                return {"OUT": value.name}
            return {"OUT": _get_text(value)}
        return {}

    def freq_opt_named(self, items: list[Any]) -> dict[str, Any]:
        """Handle named PROC FREQ options such as ORDER=FREQ."""
        names = [
            str(item).upper()
            for item in items
            if isinstance(item, Token) and str(item) != "="
        ]
        return {names[0]: names[1]} if len(names) >= 2 else {}

    def freq_opt_flag(self, items: list[Any]) -> dict[str, Any]:
        """Handle boolean flag options like NOPRINT, NOROW, NOCOL, NOPERCENT, MISSING."""
        if not items:
            return {}
        key = _get_text(items[0]).upper()
        return {key: True}

    def freq_body(self, items: list[Any]) -> list[Any]:
        return [item for item in items if item is not None]

    def freq_tables(self, items: list[Any]) -> list[Any]:
        """Handle freq_tables — returns list of FreqTableSpec."""
        specs = []
        for item in items:
            if isinstance(item, FreqTableSpec):
                specs.append(item)
            elif isinstance(item, list):
                specs.extend([s for s in item if isinstance(s, FreqTableSpec)])
        return specs

    def freq_by(self, items: list[Any]) -> ByNode:
        """Handle a PROC FREQ BY statement."""
        names = next((item for item in items if isinstance(item, list)), [])
        return ByNode(variables=[str(name) for name in names])

    def freq_weight(self, items: list[Any]) -> dict[str, Any]:
        names = self._stmt_names(items)
        return {"action": "weight", "variable": names[0]} if names else {}

    def freq_exact(self, items: list[Any]) -> dict[str, Any]:
        return {"action": "exact", "statistics": self._stmt_names(items)}

    def freq_table_spec(self, items: list[Any]) -> FreqTableSpec:
        """Handle freq_table_spec — single table like 'a * b / norow'."""
        var_names = []
        options = {}
        for item in items:
            if isinstance(item, Token):
                continue  # skip *, ., / tokens
            if isinstance(item, dict):
                options.update(item)
            elif isinstance(item, list):
                for sub in item:
                    if isinstance(sub, dict):
                        options.update(sub)
                    elif sub is not None:
                        name = _get_name(sub)
                        if name:
                            var_names.append(name)
            else:
                name = _get_name(item)
                if name:
                    var_names.append(name)
        return FreqTableSpec(var_names=var_names, options=options)

    def freq_stmt(self, items: list[Any]) -> Any:
        return items[0] if items else None

    # ── PROC LIFETEST ─────────────────────────────

    def proc_lifetest(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict):
                options.update(item)
            elif isinstance(item, WhereNode):
                statements.append(item)
        return ProcNode(proc_name="LIFETEST", options=options, statements=statements)

    def lifetest_opt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def lifetest_stmt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def lifetest_data_opt(self, items: list[Any]) -> dict[str, Any]:
        ref = next((item for item in items if isinstance(item, DatasetRefNode)), None)
        return {"DATA": ref} if ref is not None else {}

    def lifetest_outsurv_opt(self, items: list[Any]) -> dict[str, Any]:
        ref = next((item for item in items if isinstance(item, DatasetRefNode)), None)
        return {"OUTSURV": ref} if ref is not None else {}

    def lifetest_named_opt(self, items: list[Any]) -> dict[str, Any]:
        names = [str(item).upper() for item in items
                 if isinstance(item, Token) and str(item) != "="]
        return {names[0]: names[1]} if len(names) >= 2 else {}

    def lifetest_alpha_opt(self, items: list[Any]) -> dict[str, Any]:
        value = next(item for item in items
                     if isinstance(item, Token) and item.type == "NUMBER")
        return {"ALPHA": float(str(value))}

    def lifetest_by_stmt(self, items: list[Any]) -> dict[str, Any]:
        variables = next((item for item in items if isinstance(item, list)), [])
        return {"BY": [str(name).upper() for name in variables]}

    def lifetest_flag_opt(self, items: list[Any]) -> dict[str, Any]:
        name = next((str(item).upper() for item in items if isinstance(item, Token)), "")
        return {name: True} if name else {}

    def lifetest_plot_piece(self, items: list[Any]) -> str:
        return _get_text(items[0]) if items else ""

    def lifetest_plot_opt(self, items: list[Any]) -> dict[str, Any]:
        values = [str(item) for item in items if not isinstance(item, Token)]
        tokens = [str(item) for item in items if isinstance(item, Token)]
        return {"name": tokens[0].upper() if tokens else "", "pieces": values}

    def lifetest_plots_opt(self, items: list[Any]) -> dict[str, Any]:
        plot = next((item for item in items if isinstance(item, dict)), {})
        return {"PLOTS": plot}

    def lifetest_timelist_opt(self, items: list[Any]) -> dict[str, Any]:
        values = [float(str(item)) for item in items
                  if isinstance(item, Token) and item.type == "NUMBER"]
        return {"TIMELIST": values}

    def lifetest_time_stmt(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item) for item in items if isinstance(item, Token)]
        star_index = tokens.index("*") if "*" in tokens else -1
        duration_name = tokens[star_index - 1].upper() if star_index > 0 else ""
        censor_name = (
            tokens[star_index + 1].upper()
            if star_index >= 0 and star_index + 1 < len(tokens)
            else ""
        )
        values: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, list):
                values.extend(
                    value.value if isinstance(value, LiteralNode) else value
                    for value in item
                )
        return {
            "TIME_VAR": duration_name,
            "CENSOR_VAR": censor_name,
            "CENSOR_VALUES": values,
        }

    def lifetest_strata_opt(self, items: list[Any]) -> dict[str, Any]:
        names = [str(item).upper() for item in items
                 if isinstance(item, Token) and item.type == "NAME"]
        lists = [item for item in items if isinstance(item, list)]
        value: Any = lists[0] if lists else (names[1] if len(names) > 1 else True)
        return {names[0]: value} if names else {}

    def lifetest_strata_stmt(self, items: list[Any]) -> dict[str, Any]:
        variables: list[str] = []
        strata_options: dict[str, Any] = {}
        for item in items:
            if isinstance(item, list) and not variables:
                variables = [str(name).upper() for name in item]
            elif isinstance(item, dict):
                strata_options.update(item)
        return {"STRATA": variables, "STRATA_OPTIONS": strata_options}

    def lifetest_where_stmt(self, items: list[Any]) -> WhereNode:
        expression = next((item for item in _non_tokens(items)), None)
        return WhereNode(condition=expression)

    def lifetest_test_stmt(self, items: list[Any]) -> dict[str, Any]:
        variables = next((item for item in items if isinstance(item, list)), [])
        return {"TEST": [str(name).upper() for name in variables]}

    # ── PROC PHREG ────────────────────────────────

    def proc_phreg(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict) and "action" not in item:
                options.update(item)
            elif item is not None:
                statements.append(item)
        return ProcNode(proc_name="PHREG", options=options, statements=statements)

    def phreg_opt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def phreg_stmt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def phreg_data_opt(self, items: list[Any]) -> dict[str, Any]:
        ref = next((item for item in items if isinstance(item, DatasetRefNode)), None)
        return {"DATA": ref} if ref is not None else {}

    def phreg_generic_opt(self, items: list[Any]) -> dict[str, Any]:
        tokens = [item for item in items if isinstance(item, Token)
                  and str(item) != "="]
        if not tokens:
            return {}
        key = str(tokens[0]).upper()
        value = _clean_token_value(tokens[1]) if len(tokens) > 1 else True
        return {key: value}

    def phreg_where_stmt(self, items: list[Any]) -> WhereNode:
        expression = next((item for item in _non_tokens(items)), None)
        return WhereNode(condition=expression)

    def phreg_class_opt(self, items: list[Any]) -> tuple[str, Any]:
        tokens = [item for item in items if isinstance(item, Token)
                  and str(item) != "="]
        if not tokens:
            return "", ""
        key = str(tokens[0]).upper()
        value = _clean_token_value(tokens[1]) if len(tokens) > 1 else True
        return key, value

    def phreg_class_item(self, items: list[Any]) -> dict[str, Any]:
        name = next(
            (str(item).upper() for item in items
             if isinstance(item, Token) and item.type == "NAME"),
            "",
        )
        options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {"name": name, "options": options}

    def phreg_class_stmt(self, items: list[Any]) -> dict[str, Any]:
        classes = [item for item in items if isinstance(item, dict)]
        global_options = dict(item for item in items if isinstance(item, tuple))
        return {"action": "class", "classes": classes, "global_options": global_options}

    def phreg_model_opt(self, items: list[Any]) -> tuple[str, Any]:
        tokens = [item for item in items if isinstance(item, Token)
                  and str(item) != "="]
        if not tokens:
            return "", ""
        return (
            str(tokens[0]).upper(),
            _clean_token_value(tokens[1]) if len(tokens) > 1 else True,
        )

    def phreg_model_stmt(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item) for item in items if isinstance(item, Token)]
        star_index = tokens.index("*") if "*" in tokens else -1
        duration = tokens[star_index - 1].upper() if star_index > 0 else ""
        censor = tokens[star_index + 1].upper() if star_index >= 0 else ""
        lists = [item for item in items if isinstance(item, list)]
        censor_values: list[Any] = []
        predictors: list[str] = []
        if lists:
            censor_values = [
                value.value if isinstance(value, LiteralNode) else value
                for value in lists[0]
            ]
        if len(lists) > 1:
            predictors = [str(name).upper() for name in lists[1]]
        model_options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {
            "action": "model",
            "duration": duration,
            "censor": censor,
            "censor_values": censor_values,
            "predictors": predictors,
            "options": model_options,
        }

    def phreg_hr_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self.phreg_model_opt(items)

    def phreg_hazardratio_stmt(self, items: list[Any]) -> dict[str, Any]:
        label = next(
            (_clean_token_value(item) for item in items
             if isinstance(item, Token) and item.type == "STRING"),
            "",
        )
        variable = next(
            (str(item).upper() for item in items
             if isinstance(item, Token) and item.type == "NAME"
             and str(item).upper() != "HAZARDRATIO"),
            "",
        )
        options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {
            "action": "hazardratio",
            "label": label,
            "variable": variable,
            "options": options,
        }

    def phreg_strata_stmt(self, items: list[Any]) -> dict[str, Any]:
        variables = next((item for item in items if isinstance(item, list)), [])
        return {"action": "strata", "variables": [str(v).upper() for v in variables]}

    def phreg_by_stmt(self, items: list[Any]) -> dict[str, Any]:
        variables = next((item for item in items if isinstance(item, list)), [])
        return {"action": "by", "variables": [str(v).upper() for v in variables]}

    # ── PROC GENMOD ───────────────────────────────

    def proc_genmod(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict) and "action" not in item:
                options.update(item)
            elif item is not None:
                statements.append(item)
        return ProcNode(proc_name="GENMOD", options=options, statements=statements)

    def genmod_opt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def genmod_stmt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def genmod_data_opt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_data_opt(items)

    def genmod_generic_opt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_generic_opt(items)

    def genmod_where_stmt(self, items: list[Any]) -> WhereNode:
        return self.phreg_where_stmt(items)

    def genmod_class_stmt(self, items: list[Any]) -> dict[str, Any]:
        classes = [item for item in items if isinstance(item, dict)]
        return {"action": "class", "classes": classes}

    def genmod_model_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self.phreg_model_opt(items)

    def genmod_model_stmt(self, items: list[Any]) -> dict[str, Any]:
        tokens = [item for item in items if isinstance(item, Token)]
        response = next(
            (str(item).upper() for item in tokens
             if item.type == "NAME" and str(item).upper() != "MODEL"),
            "",
        )
        event = next(
            (_clean_token_value(item) for item in tokens if item.type == "STRING"),
            "",
        )
        predictors = next((item for item in items if isinstance(item, list)), [])
        model_options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {
            "action": "model",
            "response": response,
            "event": str(event),
            "predictors": [str(name).upper() for name in predictors],
            "options": model_options,
        }

    def signed_number(self, items: list[Any]) -> float:
        sign = -1.0 if any(
            isinstance(item, Token) and str(item) == "-" for item in items
        ) else 1.0
        number = next(
            (float(str(item)) for item in items
             if isinstance(item, Token) and item.type == "NUMBER"),
            0.0,
        )
        return sign * number

    def genmod_estimate_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self.phreg_model_opt(items)

    def genmod_estimate_stmt(self, items: list[Any]) -> dict[str, Any]:
        label = next(
            (_clean_token_value(item) for item in items
             if isinstance(item, Token) and item.type == "STRING"),
            "",
        )
        variable = next(
            (str(item).upper() for item in items
             if isinstance(item, Token) and item.type == "NAME"
             and str(item).upper() != "ESTIMATE"),
            "",
        )
        coefficients = [float(item) for item in items if isinstance(item, float)]
        options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {
            "action": "estimate",
            "label": str(label),
            "variable": variable,
            "coefficients": coefficients,
            "options": options,
        }

    def genmod_by_stmt(self, items: list[Any]) -> dict[str, Any]:
        variables = next((item for item in items if isinstance(item, list)), [])
        return {"action": "by", "variables": [str(v).upper() for v in variables]}

    def genmod_ods_stmt(self, items: list[Any]) -> dict[str, Any]:
        ods = next((item for item in items if isinstance(item, ProcNode)), None)
        if ods is None:
            return {"action": "ods", "tables": {}}
        return {
            "action": "ods",
            "tables": ods.options.get("TABLES", {}),
            "table_items": ods.options.get("TABLE_ITEMS", []),
        }

    # ── PROC MIXED ────────────────────────────────

    def proc_mixed(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict) and "action" not in item:
                options.update(item)
            elif item is not None:
                statements.append(item)
        return ProcNode(proc_name="MIXED", options=options, statements=statements)

    def mixed_opt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def mixed_stmt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def mixed_option_value(self, items: list[Any]) -> Any:
        tokens = [item for item in items if isinstance(item, Token)]
        if not tokens:
            return ""
        base = _clean_token_value(tokens[0])
        number = next(
            (str(item) for item in tokens[1:] if item.type == "NUMBER"),
            None,
        )
        return f"{base}({number})" if number is not None else base

    def mixed_data_opt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_data_opt(items)

    def mixed_generic_opt(self, items: list[Any]) -> dict[str, Any]:
        key, value = self._mixed_named_option(items)
        return {key: value} if key else {}

    @staticmethod
    def _mixed_named_option(items: list[Any]) -> tuple[str, Any]:
        key = next(
            (str(item).upper() for item in items
             if isinstance(item, Token) and item.type == "NAME"),
            "",
        )
        value = next(
            (item for item in items if not isinstance(item, Token)),
            True,
        )
        return key, value

    def mixed_where_stmt(self, items: list[Any]) -> WhereNode:
        return self.phreg_where_stmt(items)

    def mixed_class_stmt(self, items: list[Any]) -> dict[str, Any]:
        classes = [item for item in items if isinstance(item, dict)]
        return {"action": "class", "classes": classes}

    def mixed_effect(self, items: list[Any]) -> str:
        names = [str(item).upper() for item in items
                 if isinstance(item, Token) and item.type == "NAME"]
        return "*".join(names)

    def mixed_effect_list(self, items: list[Any]) -> list[str]:
        return [str(item).upper() for item in items if isinstance(item, str)]

    def mixed_model_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self._mixed_named_option(items)

    def mixed_model_stmt(self, items: list[Any]) -> dict[str, Any]:
        response = next(
            (str(item).upper() for item in items
             if isinstance(item, Token) and item.type == "NAME"
             and str(item).upper() != "MODEL"),
            "",
        )
        effects = next((item for item in items if isinstance(item, list)), [])
        options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {
            "action": "model",
            "response": response,
            "effects": effects,
            "options": options,
        }

    def mixed_repeated_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self._mixed_named_option(items)

    def mixed_repeated_stmt(self, items: list[Any]) -> dict[str, Any]:
        variable = next(
            (str(item).upper() for item in items
             if isinstance(item, Token) and item.type == "NAME"
             and str(item).upper() != "REPEATED"),
            "",
        )
        options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {"action": "repeated", "variable": variable, "options": options}

    def mixed_lsmeans_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self._mixed_named_option(items)

    def mixed_lsmeans_stmt(self, items: list[Any]) -> dict[str, Any]:
        effect = next(
            (str(item).upper() for item in items
             if isinstance(item, Token) and item.type == "NAME"
             and str(item).upper() != "LSMEANS"),
            "",
        )
        options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {"action": "lsmeans", "effect": effect, "options": options}

    def mixed_by_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.genmod_by_stmt(items)

    def mixed_ods_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.genmod_ods_stmt(items)

    # ── PROC ICPHREG ──────────────────────────────

    def proc_icphreg(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict) and "action" not in item:
                options.update(item)
            elif item is not None:
                statements.append(item)
        return ProcNode(proc_name="ICPHREG", options=options, statements=statements)

    def icphreg_opt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def icphreg_stmt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def icphreg_data_opt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_data_opt(items)

    def icphreg_generic_opt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_generic_opt(items)

    def icphreg_where_stmt(self, items: list[Any]) -> WhereNode:
        return self.phreg_where_stmt(items)

    def icphreg_class_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_class_stmt(items)

    def icphreg_base_opt(self, items: list[Any]) -> tuple[str, Any]:
        names = [str(item).upper() for item in items
                 if isinstance(item, Token) and item.type == "NAME"]
        count = next(
            (int(float(str(item))) for item in items
             if isinstance(item, Token) and item.type == "NUMBER"),
            1,
        )
        return "BASE", {
            "METHOD": names[0] if names else "PIECEWISE",
            "NINTERVAL": count,
        }

    def icphreg_named_model_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self.phreg_model_opt(items)

    def icphreg_interval_model_stmt(self, items: list[Any]) -> dict[str, Any]:
        names = [str(item).upper() for item in items
                 if isinstance(item, Token) and item.type == "NAME"]
        predictors = next((item for item in items if isinstance(item, list)), [])
        options = {
            key: value for item in items
            if isinstance(item, tuple) and len(item) == 2
            for key, value in [item] if key
        }
        return {
            "action": "model",
            "model_type": "interval",
            "left": names[0] if names else "",
            "right": names[1] if len(names) > 1 else "",
            "predictors": [str(name).upper() for name in predictors],
            "options": options,
        }

    def icphreg_censor_model_stmt(self, items: list[Any]) -> dict[str, Any]:
        model = self.phreg_model_stmt(items)
        model["model_type"] = "right_censored"
        return model

    def icphreg_hazardratio_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_hazardratio_stmt(items)

    def icphreg_strata_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_strata_stmt(items)

    def icphreg_by_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_by_stmt(items)

    def icphreg_ods_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.genmod_ods_stmt(items)

    # ── PROC ICLIFETEST ───────────────────────────

    def proc_iclifetest(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict) and "action" not in item:
                options.update(item)
            elif item is not None:
                statements.append(item)
        return ProcNode(proc_name="ICLIFETEST", options=options, statements=statements)

    def iclifetest_opt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def iclifetest_stmt(self, items: list[Any]) -> Any:
        non_tokens = _non_tokens(items)
        return non_tokens[0] if non_tokens else None

    def iclifetest_data_opt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_data_opt(items)

    def iclifetest_named_opt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_generic_opt(items)

    def iclifetest_call_opt(self, items: list[Any]) -> dict[str, Any]:
        names = [str(item).upper() for item in items
                 if isinstance(item, Token) and item.type == "NAME"]
        value = next((_clean_token_value(item) for item in items
                      if isinstance(item, Token) and item.type == "NUMBER"), "")
        return {names[0]: {names[1]: value}} if len(names) >= 2 else {}

    def iclifetest_flag_opt(self, items: list[Any]) -> dict[str, Any]:
        name = next((str(item).upper() for item in items
                     if isinstance(item, Token) and item.type == "NAME"), "")
        return {name: True} if name else {}

    def iclifetest_time_stmt(self, items: list[Any]) -> dict[str, Any]:
        names = [str(item).upper() for item in items
                 if isinstance(item, Token) and item.type == "NAME"]
        return {
            "action": "time",
            "left": names[0] if names else "",
            "right": names[1] if len(names) > 1 else "",
        }

    def iclifetest_by_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.phreg_by_stmt(items)

    def iclifetest_where_stmt(self, items: list[Any]) -> WhereNode:
        return self.phreg_where_stmt(items)

    def iclifetest_ods_stmt(self, items: list[Any]) -> dict[str, Any]:
        return self.genmod_ods_stmt(items)

    # ── PROC IMPORT ─────────────────────────────────

    def _extract_option(self, items: list[Any]) -> tuple[str, Any]:
        """Extract key-value pair from option items (handles both tokens and AST nodes)."""
        # Filter out '=' and ';' tokens, keep everything else
        skip = {"=", ";"}
        filtered = [i for i in items if not (isinstance(i, Token) and str(i) in skip)]
        # Also check for non-token items
        non_tok = _non_tokens(items)
        # Use whichever has more items
        candidates = filtered if len(filtered) >= len(non_tok) else non_tok
        if len(candidates) >= 2:
            key = _get_name(candidates[0]).upper()
            val = candidates[1]
            if hasattr(val, 'name'):
                val = val.name
            elif hasattr(val, 'value'):
                val = val.value
            else:
                val = _get_text(val)
            if isinstance(val, str) and len(val) >= 2 and val[0] in ("'", '"') and val[-1] == val[0]:
                val = val[1:-1]
            return (key, val)
        return ("", "")

    def proc_import(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        non_tok = _non_tokens(items)
        for item in non_tok:
            if isinstance(item, tuple) and len(item) == 2:
                options[item[0].upper()] = item[1]
        return ProcNode(proc_name="IMPORT", options=options, statements=[])

    def import_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self._extract_option(items)

    def import_stmt(self, items: list[Any]) -> tuple[str, Any]:
        return self._extract_option(items)

    def import_replace(self, items: list[Any]) -> tuple[str, bool]:
        return ("REPLACE", True)

    # ── PROC EXPORT ─────────────────────────────────

    def proc_export(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        non_tok = _non_tokens(items)
        for item in non_tok:
            if isinstance(item, tuple) and len(item) == 2:
                options[item[0].upper()] = item[1]
        return ProcNode(proc_name="EXPORT", options=options, statements=[])

    def export_opt(self, items: list[Any]) -> tuple[str, Any]:
        for item in items:
            if isinstance(item, DatasetRefNode):
                return ("DATA", item)
        for item in _non_tokens(items):
            if isinstance(item, tuple) and len(item) == 2:
                return item
        return self._extract_option(items)

    def export_stmt(self, items: list[Any]) -> tuple[str, Any]:
        for item in items:
            if isinstance(item, DatasetRefNode):
                return ("DATA", item)
        return self._extract_option(items)

    def export_flag(self, items: list[Any]) -> tuple[str, Any]:
        for item in items:
            text = _get_text(item).upper()
            if text in ("LABEL", "REPLACE"):
                return (text, True)
        return ("", True)

    # ── Global statements ───────────────────────────

    def option_value(self, items: list[Any]) -> Any:
        return _clean_token_value(items[0]) if items else ""

    def option_item(self, items: list[Any]) -> tuple[str, Any]:
        filtered = [
            item for item in items
            if not (isinstance(item, Token) and str(item) in ("=", ",", ";"))
        ]
        if not filtered:
            return ("", True)

        key = _get_name(filtered[0]).upper()
        if len(filtered) == 1:
            return (key, True)

        return (key, _clean_token_value(filtered[1]))

    def libname_option(self, items: list[Any]) -> tuple[str, Any]:
        return self.option_item(items)

    def libname_stmt(self, items: list[Any]) -> Any:
        """Handle LIBNAME libref [engine] 'path' [options...];"""
        names: list[str] = []
        path = ""
        options: dict[str, Any] = {}

        for item in items:
            if isinstance(item, tuple) and len(item) == 2:
                key, value = item
                if key:
                    options[key.upper()] = value
                continue

            if not isinstance(item, Token):
                continue

            t = str(item)
            if t.upper() == "LIBNAME" or t == ";":
                continue

            if (t.startswith("'") and t.endswith("'")) or (t.startswith('"') and t.endswith('"')):
                path = t[1:-1]
            else:
                names.append(t.upper())

        libref = names[0] if len(names) >= 1 else ""
        engine = names[1] if len(names) >= 2 else ""

        return LibnameNode(libref=libref, engine=engine, path=path, options=options)

    def options_stmt(self, items: list[Any]) -> Any:
        options: dict[str, Any] = {}
        for item in items:
            if isinstance(item, tuple) and len(item) == 2:
                key, value = item
                if key:
                    options[key.upper()] = value
        return OptionsNode(options=options)

    def dataset_option_list(self, items: list[Any]) -> list[Any]:
        return [item for item in items if item is not None]

    def dataset_option(self, items: list[Any]) -> Any:
        """Parse input data set options."""
        if not items:
            return None

        # First item is the keyword token (KEEP, DROP, WHERE, RENAME)
        keyword = None
        for item in items:
            if isinstance(item, Token):
                kw = str(item).upper()
                if kw in (
                    "KEEP", "DROP", "WHERE", "RENAME", "IN",
                    "FIRSTOBS", "OBS",
                ):
                    keyword = kw
                    break

        if not keyword:
            return None

        if keyword == "KEEP":
            # KEEP = name_list
            names = []
            for item in items:
                if isinstance(item, list):
                    names.extend([_get_name(n) for n in item if n is not None])
            return {"KEEP": names}

        elif keyword == "DROP":
            # DROP = name_list
            names = []
            for item in items:
                if isinstance(item, list):
                    names.extend([_get_name(n) for n in item if n is not None])
            return {"DROP": names}

        elif keyword == "WHERE":
            # WHERE = ( expr )
            for item in items:
                if not isinstance(item, Token) and item is not None:
                    return {"WHERE": item}
            return None

        elif keyword == "RENAME":
            # RENAME = ( rename_pair+ )
            renames = {}
            for item in items:
                if isinstance(item, tuple) and len(item) == 2:
                    old, new = item
                    renames[old] = new
            return {"RENAME": renames}

        elif keyword == "IN":
            names = [
                str(item).upper()
                for item in items
                if isinstance(item, Token)
                and str(item).upper() not in ("IN", "=")
            ]
            return {"IN": names[-1]} if names else None

        elif keyword in ("FIRSTOBS", "OBS"):
            value = next(
                (
                    _clean_token_value(item)
                    for item in items
                    if isinstance(item, Token)
                    and getattr(item, "type", "") == "NUMBER"
                ),
                None,
            )
            if not isinstance(value, int):
                raise ValueError(f"{keyword}= requires an integer observation number")
            if keyword == "FIRSTOBS" and value < 1:
                raise ValueError("FIRSTOBS= requires an observation number of at least 1")
            if keyword == "OBS" and value < 0:
                raise ValueError("OBS= requires a non-negative observation number")
            return {keyword: value}

        return None

    def sql_stmt(self, items: list[Any]) -> Any:
        """Unwrap sql_stmt."""
        return items[0] if items else None

    def print_stmt(self, items: list[Any]) -> Any:
        """Handle print_stmt — VAR, ID, SUM, BY, WHERE, FORMAT."""
        if not items:
            return None
        first = items[0]
        if isinstance(first, Token):
            keyword = str(first).upper()
            names = items[1] if len(items) > 1 else []
            if isinstance(names, list) and names and not isinstance(names[0], str):
                # Already transformed
                pass
            if keyword == "VAR":
                return VarListNode(variables=names if isinstance(names, list) else [names])
            elif keyword == "ID":
                return ByNode(variables=names if isinstance(names, list) else [names])
            elif keyword == "SUM":
                return VarListNode(variables=names if isinstance(names, list) else [names])
            elif keyword == "BY":
                return ByNode(variables=names if isinstance(names, list) else [names])
        return first if not isinstance(first, Token) else None

    def freq_stmt(self, items: list[Any]) -> Any:
        """Handle freq_stmt — TABLES, BY."""
        if not items:
            return None
        first = items[0]
        if isinstance(first, Token):
            keyword = str(first).upper()
            if keyword == "TABLES":
                # items[0]=TABLES, items[1:]=result of freq_tables (list of FreqTableSpec)
                specs = []
                for item in items[1:]:
                    if isinstance(item, FreqTableSpec):
                        specs.append(item)
                    elif isinstance(item, list):
                        specs.extend([s for s in item if isinstance(s, FreqTableSpec)])
                return specs  # Return list of FreqTableSpec directly
            elif keyword == "BY":
                names = items[1] if len(items) > 1 else []
                return ByNode(variables=names if isinstance(names, list) else [names])
        return first if not isinstance(first, Token) else None

    def means_stmt(self, items: list[Any]) -> Any:
        """Handle means_stmt — VAR, CLASS, BY, OUTPUT."""
        if not items:
            return None
        first = items[0]
        if isinstance(first, Token):
            keyword = str(first).upper()
            names = items[1] if len(items) > 1 else []
            if keyword == "VAR":
                return VarListNode(variables=names if isinstance(names, list) else [names])
            elif keyword == "CLASS":
                return ClassNode(variables=names if isinstance(names, list) else [names])
            elif keyword == "BY":
                return ByNode(variables=names if isinstance(names, list) else [names])
            elif keyword == "OUTPUT":
                out_name = ""
                out_options: list[dict[str, Any]] = []
                stats: dict[str, list[str]] = {}
                for item in items[1:]:
                    if isinstance(item, Token):
                        continue
                    if isinstance(item, VariableNode):
                        out_name = item.name
                    elif isinstance(item, DatasetRefNode):
                        out_name = (
                            f"{item.libref}.{item.name}"
                            if item.libref.upper() != "WORK"
                            else item.name
                        )
                        out_options = item.options
                    elif isinstance(item, tuple) and len(item) == 2:
                        stats[item[0].upper()] = [name.upper() for name in item[1]]
                return {
                    "action": "means_output",
                    "out": out_name,
                    "out_options": out_options,
                    "stats": stats,
                }
        return first if not isinstance(first, Token) else None

    def means_output_kv(self, items: list[Any]) -> tuple[str, list[str]]:
        """STAT=name1 name2 ... in PROC MEANS OUTPUT, in VAR order."""
        names = [str(t) for t in items if isinstance(t, Token) and str(t) != "="]
        if len(names) >= 2:
            return (names[0], names[1:])
        return ("", [])

    def distinct_arg(self, items: list[Any]) -> Any:
        """DISTINCT expr inside an aggregate — mark with a wrapper call."""
        inner = None
        for item in items:
            if not isinstance(item, Token):
                inner = item
        return FunctionCallNode(name="_DISTINCT_", args=[inner])

    def export_stmt(self, items: list[Any]) -> Any:
        for item in items:
            if isinstance(item, DatasetRefNode):
                return ("DATA", item)
        return self._extract_option(items)

    # ── DATA step UPDATE ──────────────────────────────

    def update_data_stmt(self, items: list[Any]) -> UpdateDataNode:
        datasets = [item for item in _non_tokens(items) if isinstance(item, DatasetRefNode)]
        return UpdateDataNode(datasets=datasets)

    # ── SUBSTR assignment ─────────────────────────────

    def substr_assign_stmt(self, items: list[Any]) -> SubstrAssignNode:
        # items: [Token(SUBSTR), Token('('), Token(NAME), Token(','), start_expr,
        #         [Token(','), length_expr], Token(')'), Token('='), value_expr]
        target = ""
        start_expr = None
        length_expr = None
        value_expr = None
        # Find target name
        for it in items:
            if (
                isinstance(it, Token)
                and str(it).upper() not in ("SUBSTR", "(", ")", ",", "=", ";")
            ):
                target = str(it)
                break

        exprs = _non_tokens(items)
        if len(exprs) >= 1:
            start_expr = exprs[0]
        if len(exprs) >= 3:
            length_expr = exprs[1]
            value_expr = exprs[2]
        elif len(exprs) >= 2:
            value_expr = exprs[1]

        return SubstrAssignNode(target=target, start=start_expr, length=length_expr, expr=value_expr)

    # ── LENGTH statement ──────────────────────────────

    def length_stmt(self, items: list[Any]) -> LengthNode:
        items_list = [item for item in items if not isinstance(item, Token) and item is not None]
        parsed_items: list[tuple[str, int | None, bool]] = []
        for item in items_list:
            if isinstance(item, list):
                parsed_items.extend(item)
            elif isinstance(item, tuple) and len(item) == 3:
                parsed_items.append(item)
            else:
                parsed_items.append((str(item), None, False))

        # A single SAS length specification applies to the variable list that
        # precedes it: LENGTH first second $20 third 8;
        resolved: list[tuple[str, int | None, bool]] = []
        pending: list[str] = []
        for name, length, is_character in parsed_items:
            pending.append(name)
            if length is None:
                continue
            resolved.extend(
                (pending_name, length, is_character)
                for pending_name in pending
            )
            pending = []
        resolved.extend((name, None, False) for name in pending)

        return LengthNode(
            items=[(name, length) for name, length, _ in resolved],
            character_variables={
                name.upper() for name, _, is_character in resolved if is_character
            },
        )

    def length_item(self, items: list[Any]) -> list[tuple[str, int | None, bool]]:
        name = ""
        names: list[str] = []
        length = None
        is_character = False
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                # LENGTH accepts a trailing period after the width. It is
                # punctuation, not a variable name that replaces the target.
                if t == ".":
                    continue
                if t.upper() == "LENGTH":
                    continue
                if t == "$":
                    is_character = True
                    continue
                # Check if it's a NUMBER token
                if hasattr(item, 'type') and item.type == "NUMBER":
                    try:
                        length = int(t)
                    except ValueError:
                        length = None
                else:
                    name = t
            elif isinstance(item, (int, float)):
                length = int(item)
            elif isinstance(item, list):
                names.extend(item)
            elif isinstance(item, str):
                name = item
        if not names and name:
            names.append(name)
        return [(item, length, is_character) for item in names]

    # ── ATTRIB statement ──────────────────────────────

    def attrib_stmt(self, items: list[Any]) -> AttribNode:
        items_list = []
        for item in items:
            if isinstance(item, list):
                # attrib_item now returns a list of tuples
                items_list.extend(t for t in item if isinstance(t, tuple) and len(t) == 3)
            elif isinstance(item, tuple) and len(item) == 3:
                items_list.append(item)
        return AttribNode(items=items_list)

    def attrib_item(self, items: list[Any]) -> list[tuple[str, str, str]]:
        name = ""
        results = []
        for item in items:
            if isinstance(item, Token) and str(item).upper() not in ("ATTRIB",):
                name = str(item)
            elif isinstance(item, str):
                name = item
            elif isinstance(item, tuple) and len(item) == 2 and item[0]:
                results.append((name, item[0], item[1]))
        return results if results else [(name, "", "")]

    def format_spec(self, items: list[Any]) -> str:
        """Transform format spec like $10. or 8.2 into a string."""
        parts = []
        for item in items:
            if isinstance(item, Token):
                # Use .value for the actual token text
                s = str(item.value) if hasattr(item, 'value') else str(item)
                if s == "$":
                    parts.append("$")
                elif s == ".":
                    parts.append(".")
                else:
                    parts.append(s)
            elif isinstance(item, (int, float)):
                parts.append(str(int(item)))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)

    def attr_tag(self, items: list[Any]) -> tuple[str, str]:
        if not items or not isinstance(items[0], Token):
            return ("", "")
        keyword = str(items[0]).upper()
        # Filter out = tokens and find the actual value
        non_keyword = []
        for item in items[1:]:
            if isinstance(item, Token) and str(item) == "=":
                continue
            non_keyword.append(item)

        if keyword == "FORMAT":
            # format_spec returns a string
            val = non_keyword[0] if non_keyword else ""
            return ("FORMAT", str(val))
        elif keyword == "LABEL":
            val = _get_text(non_keyword[0]) if non_keyword else ""
            val = val.strip("'\"")
            return ("LABEL", val)
        elif keyword == "LENGTH":
            return ("LENGTH", "".join(_get_text(item) for item in non_keyword))
        elif keyword == "INFORMAT":
            val = _get_name(non_keyword[0]) if non_keyword else ""
            return ("INFORMAT", val)
        return ("", "")

    # ── PUT statement ─────────────────────────────────

    def put_stmt(self, items: list[Any]) -> PutNode:
        non_tok = _non_tokens(items)
        return PutNode(items=non_tok)

    def put_item(self, items: list[Any]) -> Any:
        if not items:
            return None
        return items[0] if not isinstance(items[0], Token) else _get_text(items[0])

    def put_string(self, items: list[Any]) -> str:
        return _get_text(items[0]) if items else ""

    def put_variable(self, items: list[Any]) -> PutItemNode:
        name = _get_text(items[0]) if items else ""
        return PutItemNode(expr=VariableNode(name=name))

    def put_named(self, items: list[Any]) -> PutItemNode:
        name = _get_text(items[0]) if items else ""
        return PutItemNode(expr=VariableNode(name=name), show_name=True)

    def put_format(self, items: list[Any]) -> str:
        parts = [_get_text(it) for it in items if not isinstance(it, Token) or str(it) not in (";",)]
        return "".join(parts)

    # ── CALL routines ─────────────────────────────────

    def call_stmt(self, items: list[Any]) -> Any:
        from saslite.ast.data_step import CallMissingNode
        routine = ""
        args: list[Any] = []
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t.upper() in ("CALL", "(", ")", ";"):
                    continue
                if not routine:
                    routine = t.upper()
            elif isinstance(item, list):
                args = item
        if routine in ("SYMPUT", "SYMPUTX") and len(args) >= 2:
            return CallSymputNode(macro_var=args[0], value=args[1],
                                  trim=(routine == "SYMPUTX"))
        if routine == "MISSING":
            return CallMissingNode(variables=args)
        return None

    # ── Array subscript ───────────────────────────────

    def arr_ref(self, items: list[Any]) -> ArrayRefNode:
        name = ""
        index = None
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t in ("[", "]", "{", "}"):
                    continue
                if not name:
                    name = t.upper()
            elif item is not None and index is None:
                index = item
        return ArrayRefNode(name=name, index=index)

    # ── EXISTS expression ─────────────────────────────

    def exists_expr(self, items: list[Any]) -> ExistsNode:
        sel = _non_tokens(items)
        return ExistsNode(select_node=sel[0] if sel else None)

    def not_exists_expr(self, items: list[Any]) -> BinaryOpNode:
        sel = _non_tokens(items)
        return BinaryOpNode(op="NOT", left=ExistsNode(select_node=sel[0] if sel else None))

    def calculated_ref(self, items: list[Any]) -> CalculatedNode:
        """CALCULATED name — reference to a computed column in SELECT."""
        # With keep_all_tokens: [CALCULATED, NAME]
        name_token = None
        for item in items:
            n = _get_name(item)
            if n.upper() != "CALCULATED":
                name_token = item
                break
        name = _get_name(name_token) if name_token is not None else ""
        return CalculatedNode(name=name)

    def scalar_subquery(self, items: list[Any]) -> ScalarSubqueryNode:
        """(SELECT ...) as scalar subquery expression."""
        sel = _non_tokens(items)
        return ScalarSubqueryNode(select_node=sel[0] if sel else None)

    # ── Window functions ──────────────────────────────

    def window_func(self, items: list[Any]) -> Any:
        from saslite.ast.expressions import WindowFuncNode
        func_name = ""
        args: list[Any] = []
        spec: dict[str, Any] = {}
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t in ("(", ")") or t.upper() == "OVER":
                    continue
                if not func_name:
                    func_name = t.upper()
            elif isinstance(item, dict):
                spec = item
            elif isinstance(item, list):
                args = item
        return WindowFuncNode(
            func_name=func_name,
            args=args,
            partition_by=spec.get("partition", []),
            order_by=spec.get("order", []),
        )

    def window_spec(self, items: list[Any]) -> dict[str, Any]:
        partition: list[str] = []
        order: list[tuple[str, bool]] = []
        for item in items:
            if isinstance(item, list):
                if item and isinstance(item[0], tuple):
                    order = item
                elif item and isinstance(item[0], str):
                    partition = item
            elif isinstance(item, tuple):
                order.append(item)
        return {"partition": partition, "order": order}

    def window_name_list(self, items: list[Any]) -> list[str]:
        return [str(t).upper() for t in items
                if isinstance(t, Token) and str(t) != ","]

    def window_order_item(self, items: list[Any]) -> tuple[str, bool]:
        name = ""
        ascending = True
        for t in items:
            if isinstance(t, Token):
                s = str(t).upper()
                if s == "DESC":
                    ascending = False
                elif s == "ASC":
                    pass
                elif s != ",":
                    if not name:
                        name = s
        return (name, ascending)

    # ── PROC APPEND ───────────────────────────────────

    def proc_append(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        for item in _non_tokens(items):
            if isinstance(item, tuple) and len(item) == 2:
                key, val = item
                if hasattr(val, "name"):
                    options[key.upper()] = val.name
                else:
                    options[key.upper()] = _get_text(val)
        return ProcNode(proc_name="APPEND", options=options)

    def append_opt(self, items: list[Any]) -> tuple[str, Any]:
        return self._extract_option(items)

    # ── PROC DATASETS ─────────────────────────────────

    def proc_datasets(self, items: list[Any]) -> ProcNode:
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict):
                if "action" in item:
                    # This is a ds_stmt action dict — goes to statements
                    statements.append(item)
                else:
                    # This is an options dict (from ds_opt)
                    options.update(item)
            elif isinstance(item, list):
                statements.extend(item)
            elif item is not None:
                statements.append(item)
        return ProcNode(proc_name="DATASETS", options=options, statements=statements)

    def ds_opt(self, items: list[Any]) -> dict[str, Any]:
        key, val = self._extract_option(items)
        if hasattr(val, "name"):
            val = val.name
        key = "LIBRARY" if key.upper() == "LIB" else key.upper()
        return {key: val}

    def ds_nolist_opt(self, items: list[Any]) -> dict[str, Any]:
        return {"NOLIST": True}

    def ds_nodetails_opt(self, items: list[Any]) -> dict[str, Any]:
        return {"NODETAILS": True}

    def ds_kill_opt(self, items: list[Any]) -> dict[str, Any]:
        return {"KILL": True}

    def ds_memtype_opt(self, items: list[Any]) -> dict[str, Any]:
        values = _non_tokens(items)
        value = _get_text(values[-1]) if values else "DATA"
        return {"MEMTYPE": value.upper()}

    def ds_stmt(self, items: list[Any]) -> dict[str, Any]:
        """Transform PROC DATASETS sub-statement into a structured dict."""
        tokens = [str(t).upper() for t in items if isinstance(t, Token)]
        non_tokens = [item for item in items if not isinstance(item, Token) and item is not None]

        if any(t == "DELETE" for t in tokens):
            names = []
            for item in non_tokens:
                if isinstance(item, list):
                    names.extend(item)
                elif isinstance(item, str):
                    names.append(item)
            return {"action": "delete", "names": names}

        if any(t == "CONTENTS" for t in tokens):
            name = ""
            for item in non_tokens:
                if isinstance(item, str):
                    name = item
            return {"action": "contents", "name": name}

        if any(t == "MODIFY" for t in tokens):
            name = non_tokens[0] if non_tokens else ""
            rename = non_tokens[1] if len(non_tokens) > 1 else {}
            return {"action": "modify", "name": name, "rename": rename}

        return {"action": "unknown", "items": non_tokens}

    # ── FILENAME ──────────────────────────────────────

    def filename_stmt(self, items: list[Any]) -> FilenameNode:
        fileref = ""
        filepath = ""
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t.upper() == "FILENAME" or t == ";":
                    continue
                if (t.startswith("'") and t.endswith("'")) or (t.startswith('"') and t.endswith('"')):
                    filepath = t[1:-1]
                else:
                    fileref = t.upper()
        return FilenameNode(fileref=fileref, filepath=filepath)

    # ── Generic helpers for new PROCs ─────────────────

    def _generic_proc(self, proc_name: str, items: list[Any]) -> ProcNode:
        """Build a ProcNode from generic option dicts / tuples and statements."""
        options: dict[str, Any] = {}
        statements: list[Any] = []
        for item in _non_tokens(items):
            if isinstance(item, dict):
                if "action" in item:
                    statements.append(item)
                else:
                    options.update(item)
            elif isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
                options[item[0].upper()] = item[1]
            elif isinstance(item, list):
                statements.extend(item)
            elif item is not None:
                statements.append(item)
        return ProcNode(proc_name=proc_name, options=options, statements=statements)

    def _generic_opt(self, items: list[Any]) -> dict[str, Any]:
        """Build an options dict from `KEY = value` or flag tokens."""
        key = ""
        value: Any = True
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t in ("=", ";"):
                    continue
                if not key:
                    key = t.upper()
                else:
                    value = _clean_token_value(item)
            elif item is not None:
                if hasattr(item, "name"):
                    value = item.name
                else:
                    value = _clean_token_value(item)
        return {key: value} if key else {}

    @staticmethod
    def _stmt_names(items: list[Any]) -> list[str]:
        """Extract a name list from statement items (skipping the keyword token)."""
        for item in items:
            if isinstance(item, list):
                return [n for n in item if isinstance(n, str)]
        return []

    # ── PROC TRANSPOSE ────────────────────────────────

    def proc_transpose(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("TRANSPOSE", items)

    def transpose_opt(self, items: list[Any]) -> dict[str, Any]:
        key = next(
            (str(item).upper() for item in items if isinstance(item, Token)
             and str(item).upper() in {"DATA", "OUT", "PREFIX", "NAME", "LABEL"}),
            "",
        )
        for item in items:
            if isinstance(item, DatasetRefNode):
                return {key or "OUT": item}
        return self._generic_opt(items)

    def transpose_var(self, items: list[Any]) -> dict[str, Any]:
        return {"_VAR": self._stmt_names(items)}

    def transpose_id(self, items: list[Any]) -> dict[str, Any]:
        return {"_ID": self._stmt_names(items)}

    def transpose_by(self, items: list[Any]) -> dict[str, Any]:
        return {"_BY": self._stmt_names(items)}

    # ── PROC UNIVARIATE ───────────────────────────────

    def proc_univariate(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("UNIVARIATE", items)

    def univariate_opt(self, items: list[Any]) -> dict[str, Any]:
        return self._generic_opt(items)

    def univariate_var(self, items: list[Any]) -> VarListNode:
        return VarListNode(variables=self._stmt_names(items))

    def univariate_by(self, items: list[Any]) -> ByNode:
        return ByNode(variables=self._stmt_names(items))

    # ── PROC COMPARE ──────────────────────────────────

    def proc_compare(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("COMPARE", items)

    def compare_opt(self, items: list[Any]) -> dict[str, Any]:
        return self._generic_opt(items)

    def compare_var(self, items: list[Any]) -> VarListNode:
        return VarListNode(variables=self._stmt_names(items))

    def compare_id(self, items: list[Any]) -> ByNode:
        return ByNode(variables=self._stmt_names(items))

    # ── PROC COPY ─────────────────────────────────────

    def proc_copy(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("COPY", items)

    def copy_opt(self, items: list[Any]) -> dict[str, Any]:
        return self._generic_opt(items)

    def copy_select(self, items: list[Any]) -> dict[str, Any]:
        return {"_SELECT": self._stmt_names(items)}

    def copy_exclude(self, items: list[Any]) -> dict[str, Any]:
        return {"_EXCLUDE": self._stmt_names(items)}

    # ── PROC FORMAT ───────────────────────────────────

    def proc_format(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("FORMAT", items)

    def format_proc_opt(self, items: list[Any]) -> dict[str, Any]:
        for item in items:
            if isinstance(item, DatasetRefNode):
                return {"CNTLIN": item}
        return self._generic_opt(items)

    def value_stmt(self, items: list[Any]) -> dict[str, Any]:
        """VALUE [$]name range=label ... — returns a custom-format definition."""
        fmt_name = ""
        is_char = False
        ranges: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t == "$":
                    is_char = True
                elif t.upper() not in ("VALUE", ";"):
                    if not fmt_name:
                        fmt_name = t.upper()
            elif isinstance(item, dict):
                ranges.append(item)
        return {"action": "value", "name": fmt_name, "char": is_char, "ranges": ranges}

    def value_range(self, items: list[Any]) -> dict[str, Any]:
        keys: list[Any] = []
        label = ""
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t in ("=", ","):
                    continue
                if (t.startswith("'") and t.endswith("'")) or (t.startswith('"') and t.endswith('"')):
                    label = t[1:-1]
            elif isinstance(item, tuple):
                keys.append(item)
            elif isinstance(item, str):
                label = item
        return {"keys": keys, "label": label}

    def value_label(self, items: list[Any]) -> str:
        token = next((item for item in items if isinstance(item, Token)), None)
        if token is None:
            return ""
        text = str(token)
        if (text.startswith("'") and text.endswith("'")) or (
            text.startswith('"') and text.endswith('"')
        ):
            return text[1:-1]
        return text

    def value_key_range(self, items: list[Any]) -> tuple[str, Any, Any]:
        nums = [float(str(t)) for t in items if isinstance(t, Token) and str(t) not in ("-",)]
        return ("range", nums[0] if nums else None, nums[1] if len(nums) > 1 else None)

    def value_key_low(self, items: list[Any]) -> tuple[str, Any, Any]:
        nums = [float(str(t)) for t in items
                if isinstance(t, Token) and str(t) not in ("-",) and str(t).upper() != "LOW"]
        return ("range", float("-inf"), nums[0] if nums else None)

    def value_key_high(self, items: list[Any]) -> tuple[str, Any, Any]:
        nums = [float(str(t)) for t in items
                if isinstance(t, Token) and str(t) not in ("-",) and str(t).upper() != "HIGH"]
        return ("range", nums[0] if nums else None, float("inf"))

    def value_key_other(self, items: list[Any]) -> tuple[str, Any, Any]:
        return ("other", None, None)

    def value_key_num(self, items: list[Any]) -> tuple[str, Any, Any]:
        for t in items:
            if isinstance(t, Token):
                return ("exact", float(str(t)), None)
        return ("exact", None, None)

    def value_key_str(self, items: list[Any]) -> tuple[str, Any, Any]:
        for t in items:
            if isinstance(t, Token):
                s = str(t)
                if len(s) >= 2 and s[0] in ("'", '"') and s[-1] == s[0]:
                    s = s[1:-1]
                return ("exact", s, None)
        return ("exact", "", None)

    # ── PROC TABULATE ─────────────────────────────────

    def proc_tabulate(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("TABULATE", items)

    def tabulate_opt(self, items: list[Any]) -> dict[str, Any]:
        return self._generic_opt(items)

    def tabulate_class(self, items: list[Any]) -> ClassNode:
        return ClassNode(variables=self._stmt_names(items))

    def tabulate_var(self, items: list[Any]) -> VarListNode:
        return VarListNode(variables=self._stmt_names(items))

    def tabulate_by(self, items: list[Any]) -> ByNode:
        return ByNode(variables=self._stmt_names(items))

    def tabulate_table(self, items: list[Any]) -> dict[str, Any]:
        terms = []
        for item in items:
            if isinstance(item, list):
                terms = item
        return {"action": "table", "terms": terms}

    def tabulate_expr(self, items: list[Any]) -> list[Any]:
        return [item for item in items if isinstance(item, list)]

    def tabulate_dimension(self, items: list[Any]) -> list[str]:
        return [value for item in items if isinstance(item, list) for value in item]

    def tabulate_term(self, items: list[Any]) -> list[str]:
        result: list[str] = []
        for item in items:
            if isinstance(item, list):
                result.extend(str(value).upper() for value in item)
            elif isinstance(item, Token) and str(item) != "*":
                result.append(str(item).upper())
        return result

    def tabulate_factor(self, items: list[Any]) -> list[str]:
        return [str(item).upper() for item in items
                if isinstance(item, Token) and str(item) not in {"(", ")"}]

    # ── PROC REPORT ───────────────────────────────────

    def proc_report(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("REPORT", items)

    def report_opt(self, items: list[Any]) -> dict[str, Any]:
        option = self._generic_opt(items)
        if "NOWINDOWS" in option:
            return {"NOWD": option["NOWINDOWS"]}
        if any(key.startswith("STYLE") for key in option):
            text = next((str(item) for item in items if isinstance(item, Token)), "")
            target, attributes = _report_style_parts(text)
            result: dict[str, Any] = {"STYLE_REPORT": True}
            if target:
                result[f"STYLE_{target}_ATTRS"] = attributes
            return result
        return option

    def report_column_list(self, items: list[Any]) -> list[Any]:
        result = []
        for item in items:
            if isinstance(item, list):
                result.extend(item)
            else:
                result.append(item)
        return result

    def report_column_alias(self, items: list[Any]) -> tuple[str, str]:
        names = [str(item) for item in items if isinstance(item, Token) and item.type == "NAME"]
        return (names[0], names[1])

    def report_column_group(self, items: list[Any]) -> list[Any]:
        return next(item for item in items if isinstance(item, list))

    def report_compute(self, items: list[Any]) -> dict[str, Any]:
        return {"action": "compute"}

    def report_computed_attr(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item).upper() for item in items if isinstance(item, Token)]
        if tokens[0] in {"CHARACTER", "CHAR"}:
            return {"dtype": "character"}
        return {"length": int(float(tokens[-1]))}

    def report_computed(self, items: list[Any]) -> dict[str, Any]:
        name = next(str(item).upper() for item in items
                    if isinstance(item, Token) and item.type == "NAME")
        result = {"action": "computed", "name": name, "dtype": "numeric", "length": 8,
                  "assignments": [item for item in items if isinstance(item, AssignNode)]}
        for item in items:
            if isinstance(item, dict):
                result.update(item)
        return result

    def report_column(self, items: list[Any]) -> dict[str, Any]:
        columns = next((item for item in items if isinstance(item, list)), [])
        return {"action": "column",
                "names": [item[1] if isinstance(item, tuple) else str(item) for item in columns],
                "aliases": [item for item in columns if isinstance(item, tuple)]}

    def report_define(self, items: list[Any]) -> dict[str, Any]:
        name = ""
        attrs: list[str] = []
        label = ""
        format_name = ""
        styles: dict[str, str] = {}
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t.upper() in ("DEFINE", "/", ";", "="):
                    continue
                if t.upper().startswith("STYLE"):
                    target, attributes = _report_style_parts(t)
                    if target:
                        styles[target] = attributes
                    attrs.append(t.upper())
                    continue
                if (t.startswith("'") and t.endswith("'")) or (t.startswith('"') and t.endswith('"')):
                    label = t[1:-1]
                elif not name:
                    name = t.upper()
                else:
                    attrs.append(t.upper())
            elif isinstance(item, str):
                s = item.strip()
                if s.upper().startswith("STYLE"):
                    target, attributes = _report_style_parts(s)
                    if target:
                        styles[target] = attributes
                    attrs.append(s.upper())
                    continue
                if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
                    label = s[1:-1]
                else:
                    attrs.append(s.upper())
            elif isinstance(item, tuple):
                format_name = item[1]
        return {
            "action": "define",
            "name": name,
            "attrs": attrs,
            "label": label,
            "format": format_name,
            "styles": styles,
        }

    def report_format(self, items: list[Any]) -> tuple[str, str]:
        return ("format", next(item for item in _non_tokens(items) if isinstance(item, str)))

    def report_def_attr(self, items: list[Any]) -> str:
        parts = [str(t) for t in items if isinstance(t, Token) and str(t) not in ("=",)]
        return " ".join(parts)

    def report_order_internal(self, _items: list[Any]) -> str:
        return "ORDER=INTERNAL"

    def report_by(self, items: list[Any]) -> ByNode:
        return ByNode(variables=self._stmt_names(items))

    def report_break_opt(self, items: list[Any]) -> str:
        return next((str(item).upper() for item in items if isinstance(item, Token)), "")

    def report_break(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item).upper() for item in items if isinstance(item, Token)]
        location = "BEFORE" if "BEFORE" in tokens else "AFTER"
        variable = next(
            (token for token in tokens if token not in {"BREAK", "BEFORE", "AFTER", "/", ";"}),
            "",
        )
        options = [item for item in items if isinstance(item, str)]
        return {"action": "break", "location": location, "variable": variable, "options": options}

    def report_rbreak(self, items: list[Any]) -> dict[str, Any]:
        tokens = [str(item).upper() for item in items if isinstance(item, Token)]
        location = "BEFORE" if "BEFORE" in tokens else "AFTER"
        options = [item for item in items if isinstance(item, str)]
        return {"action": "rbreak", "location": location, "options": options}

    # ── PROC REG / LOGISTIC ───────────────────────────

    def proc_reg(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("REG", items)

    def reg_opt(self, items: list[Any]) -> dict[str, Any]:
        return self._generic_opt(items)

    def reg_model(self, items: list[Any]) -> dict[str, Any]:
        return self._parse_model_stmt(items)

    def reg_by(self, items: list[Any]) -> ByNode:
        return ByNode(variables=self._stmt_names(items))

    def reg_output(self, items: list[Any]) -> dict[str, Any]:
        return self._parse_output_stmt(items)

    def proc_logistic(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("LOGISTIC", items)

    def logistic_opt(self, items: list[Any]) -> dict[str, Any]:
        return self._generic_opt(items)

    def logistic_model(self, items: list[Any]) -> dict[str, Any]:
        return self._parse_model_stmt(items)

    def logistic_class(self, items: list[Any]) -> dict[str, Any]:
        """Parse CLASS statement for categorical variables."""
        vars_list = []
        options = {}
        for item in items:
            if isinstance(item, list):
                vars_list.extend([str(v).upper() for v in item if isinstance(v, str)])
            elif isinstance(item, str):
                vars_list.append(item.upper())
            elif isinstance(item, dict):
                options.update(item)
        return {"action": "class", "variables": vars_list, "options": options}

    def logistic_oddsratio(self, items: list[Any]) -> dict[str, Any]:
        """Parse ODDSRATIO statement."""
        vars_list = []
        options = {}
        for item in items:
            if isinstance(item, list):
                vars_list.extend([str(v).upper() for v in item if isinstance(v, str)])
            elif isinstance(item, str):
                vars_list.append(item.upper())
            elif isinstance(item, dict):
                options.update(item)
        return {"action": "oddsratio", "variables": vars_list, "options": options}

    def logistic_by(self, items: list[Any]) -> ByNode:
        return ByNode(variables=self._stmt_names(items))

    def logistic_output(self, items: list[Any]) -> dict[str, Any]:
        return self._parse_output_stmt(items)

    # ── PROC CORR ─────────────────────────────────────

    def proc_corr(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("CORR", items)

    def corr_opt(self, items: list[Any]) -> dict[str, Any]:
        return self._generic_opt(items)

    def corr_var(self, items: list[Any]) -> dict[str, Any]:
        return {"action": "var", "variables": self._stmt_names(items)}

    # ── PROC TTEST ────────────────────────────────────

    def proc_ttest(self, items: list[Any]) -> ProcNode:
        return self._generic_proc("TTEST", items)

    def ttest_opt(self, items: list[Any]) -> dict[str, Any]:
        return self._generic_opt(items)

    def ttest_var(self, items: list[Any]) -> dict[str, Any]:
        return {"action": "var", "variables": self._stmt_names(items)}

    def ttest_class(self, items: list[Any]) -> dict[str, Any]:
        return {"action": "class", "variables": self._stmt_names(items)}

    def ttest_paired(self, items: list[Any]) -> dict[str, Any]:
        names = [str(t) for t in items if isinstance(t, Token) and t.type == "NAME"]
        return {"action": "paired", "var1": names[0].upper() if len(names) > 0 else "",
                "var2": names[1].upper() if len(names) > 1 else ""}

    def model_opt(self, items: list[Any]) -> str:
        for t in items:
            if isinstance(t, Token):
                return str(t).upper()
        return ""

    def output_kv(self, items: list[Any]) -> tuple[str, Any]:
        return self._extract_option(items)

    def _parse_model_stmt(self, items: list[Any]) -> dict[str, Any]:
        """Parse MODEL y [(EVENT='1')] = x1 x2 ... [/ options];"""
        dependent = ""
        predictors: list[str] = []
        opts: list[str] = []
        event = ""
        seen_eq = False
        for item in items:
            if isinstance(item, Token):
                t = str(item)
                if t == "=":
                    # First '=' separates y from predictors; the EVENT= '='
                    # appears inside parens before any predictors, but the
                    # grammar yields it as a token too. Track only the first.
                    if not seen_eq and dependent:
                        seen_eq = True
                    continue
                if t.upper() in ("MODEL", "/", ";", "(", ")"):
                    continue
                if t.upper() == "EVENT":
                    continue
                if (t.startswith("'") and t.endswith("'")) or (t.startswith('"') and t.endswith('"')):
                    event = t[1:-1]
                    continue
                if not dependent:
                    dependent = t.upper()
                elif not seen_eq:
                    # token between dependent and '=' (shouldn't happen)
                    pass
                else:
                    opts.append(t.upper())
            elif isinstance(item, list):
                predictors = [n.upper() for n in item if isinstance(n, str)]
            elif isinstance(item, str) and item:
                opts.append(item.upper())
        return {"action": "model", "y": dependent, "x": predictors,
                "options": opts, "event": event}

    def _parse_output_stmt(self, items: list[Any]) -> dict[str, Any]:
        """Parse OUTPUT OUT=ds P=var R=var;"""
        kv: dict[str, Any] = {}
        for item in items:
            if isinstance(item, tuple) and len(item) == 2 and item[0]:
                kv[item[0].upper()] = item[1]
        return {"action": "output", **kv}
