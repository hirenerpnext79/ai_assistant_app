import json
import re
import frappe
from frappe.utils import today

SETTINGS_DOCTYPE = "Hns AI Assistant App Setting"
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
AGGREGATE_FIELD_PATTERN = re.compile(
    r"^(sum|count|avg|min|max|month|monthname|year|quarter|day|week|date)\s*\(\s*`?([a-zA-Z0-9_*]+)`?\s*\)(?:\s+as\s+`?([a-zA-Z0-9_]+)`?)?$",
    re.IGNORECASE
)
DATE_DIFF_PATTERN = re.compile(
    r"^(datediff|timediff)\s*\(\s*(.+?)\s*,\s*(.+?)\s*\)(?:\s+as\s+`?([a-zA-Z0-9_]+)`?)?$",
    re.IGNORECASE
)
SAFE_DATE_CONSTANTS = {
    "curdate()",
    "curdate",
    "now()",
    "now",
    "current_date()",
    "current_date",
    "current_timestamp()",
    "current_timestamp"
}
DATE_LITERAL_PATTERN = re.compile(r"^['\"](\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)?)['\"]$")


class ERPNextTools:
    def __init__(self):
        self.captured_data = []
        self.provider_doc = None
        self._valid_fields_cache = {}
        self._datetime_fields_cache = {}

    def is_erpnext_context_enabled(self, enable_context_override=None):
        if enable_context_override is not None:
            return int(enable_context_override) == 1
        return bool(frappe.db.get_single_value(SETTINGS_DOCTYPE, "enable_erpnext_context"))

    def set_provider(self, provider_doc):
        self.provider_doc = provider_doc

    def get_query_tool_schema(self):
        schema_str = frappe.db.get_single_value(SETTINGS_DOCTYPE, "query_tool_schema")
        if not schema_str:
            return {}
        try:
            return frappe.parse_json(schema_str)
        except Exception:
            frappe.log_error(title="Invalid Tool Schema JSON", message=schema_str)
            return {}

    def _format_where_clause(self, field, op, val):
        op_name = str(op).lower()
        if op_name == "between" and isinstance(val, list) and len(val) == 2:
            start = frappe.db.escape(str(val[0]))
            end = frappe.db.escape(str(val[1]))
            return f"{field} BETWEEN {start} AND {end}"

        if op_name in ("in", "not in") and isinstance(val, list):
            escaped_items = ", ".join(frappe.db.escape(str(v)) for v in val)
            return f"{field} {str(op).upper()} ({escaped_items})"

        return f"{field} {op} {frappe.db.escape(str(val))}"

    def _build_where_parts(self, filters):
        parsed = self._parse_filters(filters)
        where_parts = []

        if isinstance(parsed, dict):
            for field, val in parsed.items():
                if isinstance(val, list) and len(val) == 2:
                    where_parts.append(self._format_where_clause(field, val[0], val[1]))
                else:
                    where_parts.append(self._format_where_clause(field, "=", val))

        elif isinstance(parsed, list):
            for row in parsed:
                if not isinstance(row, list):
                    where_parts.append(str(row))
                elif len(row) == 4:
                    where_parts.append(self._format_where_clause(row[1], row[2], row[3]))
                elif len(row) == 3:
                    where_parts.append(self._format_where_clause(row[0], row[1], row[2]))
                elif len(row) == 2:
                    where_parts.append(self._format_where_clause(row[0], "=", row[1]))

        return where_parts

    def _build_select_clause(self, operation: str, fields: list, sum_field: str) -> str:
        if operation == "count":
            return "count(*)"
        if operation == "sum":
            return f"sum(`{sum_field}`)" if sum_field else "sum(*)"
        if isinstance(fields, list):
            return ", ".join(str(f) for f in fields)
        return str(fields) if fields else "*"

    def _build_prepared_query(
        self,
        doctype: str,
        fields: list = None,
        filters=None,
        operation: str = "list",
        order_by: str = None,
        limit: int = None,
        offset: int = 0,
        sum_field: str = None,
        group_by: str = None
    ) -> str:
        try:
            table_name = f"`tab{doctype}`" if doctype else "Unknown"
            select_clause = self._build_select_clause(operation, fields, sum_field)
            where_parts = self._build_where_parts(filters)

            query_lines = [f"SELECT {select_clause} FROM {table_name}"]
            if where_parts:
                query_lines.append(f"WHERE {' AND '.join(where_parts)}")
            if group_by:
                query_lines.append(f"GROUP BY {group_by}")
            if order_by:
                query_lines.append(f"ORDER BY {order_by}")
            if limit is not None:
                query_lines.append(f"LIMIT {limit}")
            if offset:
                query_lines.append(f"OFFSET {offset}")

            return " ".join(query_lines)
        except Exception:
            return ""

    def query_erpnext_data(
        self,
        doctype: str,
        fields: list,
        filters,
        operation: str = "list",
        order_by: str = None,
        limit: int = None,
        offset: int = 0,
        sum_field: str = None,
        group_by: str = None
    ) -> dict:
        initial_last_sql = getattr(frappe.db, "last_query", None)
        try:
            self._check_doctype_access(doctype)
            valid_fields = self._get_valid_fields(doctype)
            safe_fields, allowed_aliases = self._validate_and_sanitize_fields(fields, valid_fields, doctype)
            self._validate_sum_operation(operation, sum_field, valid_fields, doctype)

            parsed_filters = self._prepare_filters(filters, valid_fields, doctype)
            safe_group_by = self._validate_group_by(group_by, valid_fields, doctype, allowed_aliases)
            safe_order_by = self._prepare_order_by(order_by, valid_fields, doctype, allowed_aliases, operation, parsed_filters)

            meta = frappe.get_meta(doctype)
            if meta.issingle:
                data = self._query_single_doctype(doctype, safe_fields)
            elif operation == "count":
                data = self._query_count(doctype, parsed_filters)
            elif operation == "sum":
                data = self._query_sum(doctype, parsed_filters, sum_field)
            else:
                data = self._query_list(doctype, safe_fields, parsed_filters, safe_order_by, safe_group_by, limit, offset)

            data = json.loads(frappe.as_json(data))
            last_sql = (getattr(frappe.db, "last_query", None) or "").strip()

            captured_entry = {
                "doctype": doctype,
                "operation": operation,
                "final_sql_query": last_sql,
                "data": data
            }
            if safe_group_by:
                captured_entry["group_by"] = safe_group_by

            self.captured_data.append(captured_entry)
            return {"data": data}

        except Exception as e:
            error_msg = str(e)
            current_last_sql = (getattr(frappe.db, "last_query", None) or "").strip()
            if current_last_sql and current_last_sql != initial_last_sql and (doctype and f"`tab{doctype}`" in current_last_sql):
                final_sql_query = current_last_sql
            else:
                final_sql_query = self._build_prepared_query(
                    doctype=doctype,
                    fields=fields,
                    filters=filters,
                    operation=operation,
                    order_by=order_by,
                    limit=limit,
                    offset=offset,
                    sum_field=sum_field,
                    group_by=group_by
                ) or current_last_sql

            print(f"[Hns AI Assistant] Query Error on {doctype}: {error_msg}")
            print(f"[Hns AI Assistant] Prepared Query: {final_sql_query}")

            self.captured_data.append({
                "doctype": doctype,
                "error": error_msg,
                "final_sql_query": final_sql_query
            })
            return {
                "error": error_msg,
                "final_sql_query": final_sql_query
            }

    def _get_valid_fields(self, doctype: str) -> set:
        if doctype in self._valid_fields_cache:
            return self._valid_fields_cache[doctype]

        meta = frappe.get_meta(doctype)
        valid_fields = {df.fieldname for df in meta.fields if df.fieldname}
        valid_fields.update({
            "name",
            "owner",
            "creation",
            "modified",
            "modified_by",
            "docstatus",
            "idx",
            "parent",
            "parentfield",
            "parenttype"
        })
        self._valid_fields_cache[doctype] = valid_fields
        return valid_fields

    def _validate_sum_operation(self, operation: str, sum_field: str, valid_fields: set, doctype: str):
        if operation != "sum":
            return
        if not sum_field:
            raise ValueError("sum_field is required when operation='sum'.")
        if sum_field not in valid_fields:
            raise ValueError(
                f"Invalid sum field '{sum_field}' for DocType '{doctype}'. "
                f"Available fields: {sorted(valid_fields)}"
            )

    def _prepare_filters(self, filters, valid_fields: set, doctype: str):
        parsed = self._parse_filters(filters)
        self._validate_filter_fields(parsed, valid_fields, doctype)
        return self._normalize_datetime_filters(parsed, doctype)

    def _prepare_order_by(self, order_by, valid_fields, doctype, allowed_aliases, operation, parsed_filters):
        safe_order_by = self._validate_order_by(order_by, valid_fields, doctype, allowed_aliases)
        if not safe_order_by and operation == "list" and self._has_creation_filter(parsed_filters):
            return "creation desc"
        return safe_order_by

    def _query_count(self, doctype: str, filters) -> list:
        count = frappe.db.count(doctype, filters=filters)
        return [{"count": count}]

    def _query_list(self, doctype, safe_fields, parsed_filters, safe_order_by, safe_group_by, limit, offset):
        safe_limit = frappe.utils.cint(limit) if limit is not None else None
        safe_offset = frappe.utils.cint(offset) if offset is not None else 0

        query_args = {
            "doctype": doctype,
            "filters": parsed_filters,
            "fields": safe_fields,
            "order_by": safe_order_by,
            "limit_page_length": safe_limit or 0,
        }
        if safe_offset:
            query_args["limit_start"] = safe_offset
        if safe_group_by:
            query_args["group_by"] = safe_group_by

        return frappe.get_all(**query_args)

    def _extract_filter_field(self, condition):
        if not isinstance(condition, list) or not condition:
            return None
        if len(condition) == 4:
            return condition[1]
        return condition[0]

    def _validate_filter_fields(self, filters, valid_fields, doctype):
        if not filters:
            return

        fields_to_check = []
        if isinstance(filters, dict):
            fields_to_check = filters.keys()
        elif isinstance(filters, list):
            fields_to_check = [self._extract_filter_field(c) for c in filters if self._extract_filter_field(c)]

        for field in fields_to_check:
            if field not in valid_fields:
                raise ValueError(
                    f"Invalid filter field '{field}' for DocType '{doctype}'. "
                    f"Available fields: {sorted(valid_fields)}"
                )

    def _validate_date_arg(self, arg: str, valid_fields: set, doctype: str) -> str:
        stripped = arg.strip()
        date_match = DATE_LITERAL_PATTERN.match(stripped)
        if date_match:
            return f"'{date_match.group(1)}'"

        lower_val = stripped.lower()
        if lower_val in SAFE_DATE_CONSTANTS:
            return lower_val.replace("()", "") + "()"

        clean_field = stripped.strip("` \t\r\n").split(".")[-1].strip("`")
        if clean_field not in valid_fields:
            raise ValueError(
                f"Invalid field '{clean_field}' in date calculation for DocType '{doctype}'. "
                f"Available fields: {sorted(valid_fields)}"
            )
        return clean_field

    def _sanitize_field_expr(self, field_str: str, valid_fields: set, doctype: str) -> tuple:
        field_str = str(field_str).strip()
        if not field_str:
            return "", None

        agg_match = AGGREGATE_FIELD_PATTERN.match(field_str)
        if agg_match:
            func_name = agg_match.group(1).lower()
            inner_field = agg_match.group(2).strip("`")
            alias = (agg_match.group(3) or "").strip("`")

            if inner_field != "*" and inner_field not in valid_fields:
                raise ValueError(
                    f"Invalid field '{inner_field}' in aggregate '{field_str}' for DocType '{doctype}'. "
                    f"Available fields: {sorted(valid_fields)}"
                )

            expr = f"{func_name}({inner_field})"
            return (f"{expr} as {alias}" if alias else expr), (alias or None)

        datediff_match = DATE_DIFF_PATTERN.match(field_str)
        if datediff_match:
            func_name = datediff_match.group(1).upper()
            arg1 = self._validate_date_arg(datediff_match.group(2), valid_fields, doctype)
            arg2 = self._validate_date_arg(datediff_match.group(3), valid_fields, doctype)
            alias = (datediff_match.group(4) or "").strip("`")

            expr = f"{func_name}({arg1}, {arg2})"
            return (f"{expr} as {alias}" if alias else expr), (alias or None)

        clean_field = field_str.strip("` \t\r\n").split(".")[-1].strip("`")
        if clean_field not in valid_fields:
            raise ValueError(
                f"Invalid field '{clean_field}' for DocType '{doctype}'. "
                f"Available fields: {sorted(valid_fields)}"
            )

        return clean_field, None

    def _validate_and_sanitize_fields(self, fields, valid_fields, doctype):
        if not fields:
            raise ValueError(f"No fields specified for DocType '{doctype}'.")

        if fields == ["*"]:
            return ["*"], set()

        safe_fields = []
        allowed_aliases = set()

        for field in fields:
            expr, alias = self._sanitize_field_expr(field, valid_fields, doctype)
            if not expr:
                continue
            if alias:
                allowed_aliases.add(alias)
            safe_fields.append(expr)

        if not safe_fields:
            raise ValueError(f"No valid fields specified for DocType '{doctype}'.")

        return safe_fields, allowed_aliases

    def _get_combined_valid_fields(self, valid_fields, allowed_aliases=None):
        combined = set(valid_fields)
        if allowed_aliases:
            combined.update(allowed_aliases)
        return combined

    def _validate_group_by(self, group_by, valid_fields, doctype, allowed_aliases=None):
        if not group_by:
            return None

        combined_valid = self._get_combined_valid_fields(valid_fields, allowed_aliases)
        cleaned_fields = []
        for item in str(group_by).split(","):
            stripped = item.strip("` \t\r\n")
            if not stripped:
                continue
            expr, _ = self._sanitize_field_expr(stripped, combined_valid, doctype)
            if expr:
                cleaned_fields.append(expr)

        return ", ".join(cleaned_fields) if cleaned_fields else None

    def _validate_order_by(self, order_by, valid_fields, doctype, allowed_aliases=None):
        if not order_by:
            return None

        combined_valid = self._get_combined_valid_fields(valid_fields, allowed_aliases)
        cleaned_clauses = []
        for clause in str(order_by).split(","):
            tokens = clause.strip().split()
            if not tokens:
                continue

            direction = self._parse_order_direction(tokens)
            field_expr = " ".join(tokens[:-1]) if len(tokens) > 1 and direction else tokens[0]
            stripped_expr = field_expr.strip("` \t\r\n")

            expr, _ = self._sanitize_field_expr(stripped_expr, combined_valid, doctype)
            if expr:
                cleaned_clauses.append(f"{expr} {direction}".strip())

        return ", ".join(cleaned_clauses) if cleaned_clauses else None

    def _parse_order_direction(self, tokens: list) -> str:
        last_token = tokens[-1].strip("` \t\r\n,;.").lower()
        if last_token in ("desc", "descending", "decending"):
            return "desc"
        if last_token in ("asc", "ascending"):
            return "asc"
        if len(tokens) > 1:
            raise ValueError(f"Invalid order direction '{tokens[-1]}'. Use 'asc' or 'desc'.")
        return ""

    def get_system_prompt(self, provider_doc=None):
        try:
            from hns_ai_assistant_app.hns_ai_assistant_app.doctype.hns_ai_assistant_rule.hns_ai_assistant_rule import (
                get_active_rules,
            )
            from frappe.utils import now_datetime
            doctypes = self._get_doctype_list_str(provider_doc)
            today_date = f"{today()} ({now_datetime().strftime('%A')})"
            return get_active_rules(doctypes=doctypes, today_date=today_date)
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Hns AI Assistant: get_system_prompt error")
            return "You are a helpful assistant."

    def _check_doctype_access(self, doctype: str):
        if not self.provider_doc:
            return
        from hns_ai_assistant_app.api.ai_handler import check_doctype_permission
        is_allowed, msg = check_doctype_permission(self.provider_doc, doctype)
        if not is_allowed:
            frappe.throw(msg)

    def _parse_filters(self, filters):
        if isinstance(filters, (dict, list)):
            return filters
        if isinstance(filters, str) and filters:
            try:
                return frappe.parse_json(filters)
            except Exception:
                pass
        return {}

    def _get_datetime_fields(self, doctype: str) -> set:
        if doctype in self._datetime_fields_cache:
            return self._datetime_fields_cache[doctype]
        meta = frappe.get_meta(doctype)
        fields = {
            df.fieldname for df in meta.fields
            if df.fieldname and df.fieldtype in ("Datetime", "Time")
        }
        fields.update({"creation", "modified"})
        self._datetime_fields_cache[doctype] = fields
        return fields

    def _normalize_datetime_filters(self, parsed_filters, doctype):
        try:
            datetime_fields = self._get_datetime_fields(doctype)
            if isinstance(parsed_filters, dict):
                return self._normalize_dict_datetime_filters(parsed_filters, datetime_fields)
            if isinstance(parsed_filters, list):
                return self._normalize_list_datetime_filters(parsed_filters, datetime_fields)
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Hns AI Assistant: _normalize_datetime_filters error")

        return parsed_filters

    def _normalize_filter_value(self, val):
        if isinstance(val, str) and DATE_PATTERN.match(val):
            return ["between", [f"{val} 00:00:00", f"{val} 23:59:59.999999"]]
        if isinstance(val, list) and len(val) == 2:
            op, c_val = self._convert_datetime_val(val[0], val[1])
            return [op, c_val]
        return val

    def _normalize_dict_datetime_filters(self, filters: dict, datetime_fields: set) -> dict:
        return {
            field: (self._normalize_filter_value(val) if field in datetime_fields else val)
            for field, val in filters.items()
        }

    def _normalize_list_datetime_filters(self, filters: list, datetime_fields: set) -> list:
        normalized = []
        for item in filters:
            if not isinstance(item, list):
                normalized.append(item)
                continue
            field = self._extract_filter_field(item)
            if field in datetime_fields:
                if len(item) == 3:
                    op, c_val = self._convert_datetime_val(item[1], item[2])
                    normalized.append([item[0], op, c_val])
                    continue
                if len(item) == 4:
                    op, c_val = self._convert_datetime_val(item[2], item[3])
                    normalized.append([item[0], item[1], op, c_val])
                    continue
            normalized.append(item)
        return normalized

    def _convert_datetime_val(self, op, val):
        if isinstance(val, str) and DATE_PATTERN.match(val):
            if op in ("=", "=="):
                return "between", [f"{val} 00:00:00", f"{val} 23:59:59.999999"]
            if op in ("<=", ">"):
                return op, f"{val} 23:59:59.999999"
            if op in (">=", "<"):
                return op, f"{val} 00:00:00"
        if str(op).lower() == "between" and isinstance(val, list) and len(val) == 2:
            start = f"{val[0]} 00:00:00" if isinstance(val[0], str) and DATE_PATTERN.match(val[0]) else val[0]
            end = f"{val[1]} 23:59:59.999999" if isinstance(val[1], str) and DATE_PATTERN.match(val[1]) else val[1]
            return "between", [start, end]
        return op, val

    def _has_creation_filter(self, parsed_filters):
        if isinstance(parsed_filters, dict):
            return "creation" in parsed_filters
        if isinstance(parsed_filters, list):
            return any(self._extract_filter_field(c) == "creation" for c in parsed_filters)
        return False

    def _query_single_doctype(self, doctype: str, fields: list) -> list:
        doc = frappe.get_single(doctype).as_dict()
        if fields and fields != ["*"]:
            return [{f: doc.get(f) for f in fields}]
        return [doc]

    def _query_sum(self, doctype: str, filters, sum_field: str) -> list:
        result = frappe.get_all(
            doctype,
            filters=filters,
            fields=[f"sum(`{sum_field}`) as total"]
        )
        total = 0
        if result and result[0].get("total") is not None:
            total = result[0].get("total")
        return [{"sum": total}]

    def _get_doctype_list_str(self, provider_doc) -> str:
        try:
            if not provider_doc:
                return "All ERPNext DocTypes"
            from hns_ai_assistant_app.api.ai_handler import get_all_allowed_doctypes
            allowed_doctypes = get_all_allowed_doctypes(provider_doc)
            if not allowed_doctypes:
                return "None (You currently do not have access to any DocTypes. If the user asks for data, tell them they must configure the Allowed DocTypes table first.)"
            if "*" in allowed_doctypes:
                return "All ERPNext DocTypes"
            return "\n".join(sorted(allowed_doctypes))
        except Exception as e:
            frappe.log_error(frappe.get_traceback(), "Hns AI Assistant: _get_doctype_list_str error")
            return f"Error retrieving doctypes: {str(e)}"
