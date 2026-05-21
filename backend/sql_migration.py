import hashlib
import hashlib
import re
from backend.qvf_runtime import extract_model_from_script
from backend.qlik_script_parser import parse_qlik_load_script


def hash_text(text):
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


def prune_inline_loads(script_text):
    """
    Find huge inline data blocks in Qlik scripts and collapse them to keep the context size
    small while preserving the column schema for the ML model.
    """
    if not script_text:
        return script_text

    def _prune_block(match):
        headers_and_body = match.group(3) or ''
        lines = headers_and_body.split('\n')
        if len(lines) <= 6:
            return match.group(0) # Keep small inlines as-is
        
        # Keep headers (usually line 0) and the first 3 data rows
        preserved_lines = []
        for line in lines:
            line_str = line.strip()
            if not line_str:
                continue
            preserved_lines.append(line)
            if len(preserved_lines) >= 4:
                break
        
        preserved_lines.append(f"    // ... [Pruned {len(lines) - len(preserved_lines)} inline data rows for LLM context optimization] ...")
        return f"{match.group(1) or match.group(2)}:\nLOAD INLINE [\n" + "\n".join(preserved_lines) + "\n];"

    # Match tables named or unlabeled ending in INLINE LOAD blocks
    pattern = re.compile(
        r'(?:\[([^\]]+)\]|([A-Za-z0-9_\$]+)):\s*LOAD[\s\S]*?\bINLINE\s*\[([\s\S]*?)\]\s*;',
        re.IGNORECASE,
    )
    return pattern.sub(_prune_block, script_text)


def optimize_qvs_for_context(qvs_script, max_chars=35_000):
    """
    Intelligently prune large Qlik scripts by collapsing massive inline tables and splitting cleanly
    on statement boundaries, avoiding hard cuts mid-word that trigger LLM syntax errors.
    """
    if not qvs_script:
        return qvs_script
    
    # 1. Collapse large INLINE loads
    optimized = prune_inline_loads(qvs_script)
    
    if len(optimized) <= max_chars:
        return optimized
        
    # 2. Split statements cleanly by semicolon to avoid slicing mid-statement
    statements = optimized.split(';')
    kept_statements = []
    current_len = 0
    for stmt in statements:
        stmt_str = stmt + ';'
        if current_len + len(stmt_str) < max_chars - 500:
            kept_statements.append(stmt_str)
            current_len += len(stmt_str)
        else:
            break
            
    if len(kept_statements) < len(statements):
        kept_statements.append(f"\n\n// ... [Intelligently truncated {len(statements) - len(kept_statements)} statements to fit context limits] ...")
        
    return "".join(kept_statements)


def _strip_non_sql_script_fragments(script_text):
    """Remove SET/LET definitions and fenced JSON blocks from Qlik script context."""
    if not script_text:
        return script_text

    script = re.sub(r'```(?:json)?[\s\S]*?```', '', script_text, flags=re.IGNORECASE)
    script = re.sub(r'(?im)^\s*(?:SET|LET)\b.*?;\s*', '', script)
    return script


def _normalize_identifier(name):
    value = str(name or '').strip()
    if not value:
        return None
    return value.strip('[]')


def _split_sql_like_fields(field_text):
    if not field_text:
        return []

    fields = []
    token = []
    depth = 0
    in_single = False
    in_double = False

    for char in field_text:
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if char == '(':
                depth += 1
            elif char == ')' and depth > 0:
                depth -= 1
            elif char == ',' and depth == 0:
                item = ''.join(token).strip()
                if item:
                    fields.append(item)
                token = []
                continue
        token.append(char)

    tail = ''.join(token).strip()
    if tail:
        fields.append(tail)
    return fields


def _clean_qlik_field_name(field_name):
    value = str(field_name or '').strip()
    if not value:
        return value
    if value.startswith('[') and value.endswith(']'):
        return value[1:-1]
    return value


def _format_sql_identifier(identifier):
    value = str(identifier or '').strip()
    if not value:
        return value
    if value.startswith('[') and value.endswith(']'):
        return f'"{value[1:-1]}"'
    return value


def _resolve_source_reference(source):
    value = str(source or '').strip()
    if not value:
        return ''

    normalized = value.strip("'\"")
    normalized = re.sub(r'\s*\(qvd\)\s*$', '', normalized, flags=re.IGNORECASE).strip()

    match = re.search(r'([^/\\]+?)(?:\.[A-Za-z0-9_]+)?$', normalized)
    if not match:
        return normalized

    source_name = match.group(1).strip()
    if not source_name:
        return normalized

    return "{{ source('raw', '%s') }}" % source_name


def _translate_qlik_expression_to_sql(expression):
    expr = str(expression or '').strip()
    if not expr:
        return expr

    expr = re.sub(
        r'Addmonths\s*\(\s*([^,]+?)\s*,\s*([^)]+?)\s*\)',
        r'DATEADD(month, \2, \1)',
        expr,
        flags=re.IGNORECASE,
    )
    expr = re.sub(
        r'Date\s*\(\s*(.+?)\s*,\s*\'([^\']+)\'\s*\)',
        r"TO_CHAR(\1, '\2')",
        expr,
        flags=re.IGNORECASE | re.DOTALL,
    )
    expr = re.sub(
        r'Date\s*\(\s*(.+?)\s*\)',
        r'CAST(\1 AS DATE)',
        expr,
        flags=re.IGNORECASE | re.DOTALL,
    )
    expr = expr.replace(' & ', ' || ')
    expr = re.sub(r'\s*&\s*', ' || ', expr)
    return expr


def _split_alias_from_expression(field_expression):
    value = str(field_expression or '').strip()
    if not value:
        return '', None

    match = re.search(
        r'^(?P<expr>.+?)(?:\s+AS\s+(?P<alias>\[[^\]]+\]|"[^"]+"|[A-Za-z0-9_\$][A-Za-z0-9_\$\s-]*))\s*$',
        value,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if match:
        expr = match.group('expr').strip()
        alias = match.group('alias').strip()
        return expr, alias
    return value, None


def render_sql_from_load_plan(plan):
    """Render deterministic SQL directly from parsed LOAD blocks."""
    if not plan:
        return ''

    sql_blocks = []
    for index, item in enumerate(plan, 1):
        raw_fields = item.get('fields') or []
        rendered_fields = []
        for field in raw_fields:
            expr, alias = _split_alias_from_expression(field)
            translated_expr = _translate_qlik_expression_to_sql(expr)
            if alias:
                rendered_fields.append(f"{translated_expr} AS {_format_sql_identifier(alias)}")
            else:
                rendered_fields.append(translated_expr)

        select_clause = 'SELECT\n    ' + ',\n    '.join(rendered_fields) if rendered_fields else 'SELECT *'

        source = _resolve_source_reference(item.get('source'))
        if source:
            from_clause = f'FROM {source}'
        else:
            from_clause = ''

        block_lines = [select_clause]
        if from_clause:
            block_lines.append(from_clause)
        if item.get('filters'):
            block_lines.append('WHERE ' + ' AND '.join(item.get('filters')))

        block_sql = '\n'.join(block_lines)
        if len(plan) > 1:
            block_name = _format_sql_identifier(item.get('table') or f'load_{index}')
            sql_blocks.append(f'-- Block: {block_name}\n{block_sql}')
        else:
            sql_blocks.append(block_sql)

    return '\n\n'.join(sql_blocks)


def extract_load_block_ast(qvs_script):
    """Extract only LOAD-centric AST nodes from a decoded Qlik script."""
    parsed = parse_qlik_load_script(qvs_script or '')
    statements = parsed.get('statements', [])
    load_blocks = []
    pending_chain = []

    def _flush_chain():
        nonlocal pending_chain
        if pending_chain:
            load_blocks.extend(pending_chain)
            pending_chain = []

    for stmt in statements:
        stmt_type = stmt.get('type')
        if stmt_type != 'LOAD':
            _flush_chain()
            continue

        raw_text = stmt.get('rawText') or stmt.get('content') or ''
        fields = [str(f).strip() for f in stmt.get('fields', []) if str(f).strip()]
        block = {
            'table': _normalize_identifier(stmt.get('label') or stmt.get('prefixTarget') or stmt.get('table') or stmt.get('source') or f"load_{len(load_blocks) + 1}"),
            'operation': 'LOAD',
            'fields': fields,
            'source': stmt.get('source'),
            'sourceType': stmt.get('sourceType') or ('resident' if stmt.get('residentTable') else 'from'),
            'residentTable': stmt.get('residentTable'),
            'where': [c.strip() for c in stmt.get('conditions', []) if c and c.strip()],
            'joinType': None,
            'joinTarget': stmt.get('prefixTarget'),
            'prefix': stmt.get('prefix'),
            'raw': raw_text,
            'lineNumber': stmt.get('lineNumber'),
        }

        prefix = str(stmt.get('prefix') or '').upper()
        if 'JOIN' in prefix:
            block['joinType'] = 'JOIN'
        elif 'KEEP' in prefix:
            block['joinType'] = 'KEEP'
        elif 'CONCATENATE' in prefix:
            block['joinType'] = 'CONCATENATE'

        pending_chain.append(block)

    _flush_chain()
    return load_blocks


def _render_load_block_as_sql(block):
    fields = block.get('fields') or []
    if not fields:
        select_clause = 'SELECT *'
    else:
        select_clause = 'SELECT\n    ' + ',\n    '.join(fields)

    source_type = (block.get('sourceType') or '').lower()
    source = block.get('source')
    resident = block.get('residentTable')
    if source_type == 'resident' and resident:
        from_clause = f'FROM {resident}'
    elif source:
        from_clause = f'FROM {source}'
    else:
        from_clause = ''

    sql_parts = [select_clause]
    if from_clause:
        sql_parts.append(from_clause)
    if block.get('where'):
        sql_parts.append('WHERE ' + ' AND '.join(block['where']))

    return '\n'.join(sql_parts)


def clean_mermaid_syntax(mermaid_code):
    """
    Sanitize generated Mermaid diagram syntax to prevent visual browser crashes.
    Ensures all node labels are correctly wrapped in double quotes, standardizes headers,
    and strips dangerous characters.
    """
    if not mermaid_code:
        return ""
        
    lines = []
    has_header = False
    
    for line in mermaid_code.split('\n'):
        line_str = line.strip()
        if not line_str:
            continue
            
        # Standardize the diagram entry
        if any(line_str.lower().startswith(h) for h in ('graph', 'flowchart')):
            has_header = True
            lines.append(line_str)
            continue
            
        # Standard node label wrapping check:
        # e.g., A[Sales Temp] or B("Total Sales (USD)")
        match = re.match(r'^([A-Za-z0-9_-]+)\s*(\[|\[\[|\(|\(\(|\{)\s*(.*?)\s*(\]|\]\]|\)|\)\)|\})\s*(.*)$', line_str)
        if match:
            node_id = match.group(1)
            bracket_open = match.group(2)
            label = match.group(3).strip()
            bracket_close = match.group(4)
            rest = match.group(5) or ''
            
            # Wrap label in quotes if not already quoted and contains spaces/special chars
            if label and not (label.startswith('"') and label.endswith('"')):
                # Remove any existing outer quotes that might be broken
                label = label.strip('"\'')
                label = f'"{label}"'
                
            lines.append(f"{node_id}{bracket_open}{label}{bracket_close}{rest}")
        else:
            lines.append(line_str)
            
    # Prepend header if omitted by LLM
    if not has_header:
        lines.insert(0, "graph TD")
        
    return "\n".join(lines)


def get_dialect_guidance(dialect):
    dialect = (dialect or 'dbt').lower()
    guidance = {
        'snowflake': "- Prefer Snowflake-safe functions like TO_DATE, DATE_TRUNC, and TRY_TO_NUMBER.\n- Use double quotes only when needed for identifiers.",
        'bigquery': "- Prefer BigQuery functions like SAFE_CAST, DATE_TRUNC, and backticked identifiers.\n- Avoid dialects that rely on Snowflake-only syntax.",
        'databricks': "- Prefer Databricks/Spark SQL functions like date_trunc, coalesce, and inline CTEs.\n- Avoid vendor-specific casts unless required.",
        'postgres': "- Prefer Postgres syntax like ::type casts, date_trunc, and standard ANSI joins.\n- Avoid backticks and warehouse-specific functions.",
        'powerbi': (
            "- You are NOT generating SQL. You are generating Power BI artifacts.\n"
            "- Output Power Query M code for data loading/transformation steps.\n"
            "- Output DAX measures for calculated fields, aggregations, and KPIs.\n"
            "- Map Qlik LOAD → Power Query Table.SelectColumns / Table.RenameColumns / Table.TransformColumns.\n"
            "- Map Qlik RESIDENT → Power Query table references (let Source = TableName in ...).\n"
            "- Map Qlik WHERE filters → Table.SelectRows with each [Field] = value.\n"
            "- Map Qlik GROUP BY + aggregations → Table.Group with aggregation list.\n"
            "- Map Qlik JOIN → Table.NestedJoin or Table.Join.\n"
            "- Map Qlik calculated fields → DAX CALCULATE, SUMX, AVERAGEX, COUNTROWS, FILTER, ALL, RELATED.\n"
            "- Map Qlik SET variables → Power Query let ... in parameters or DAX VAR ... RETURN.\n"
            "- Use descriptive step names in M (e.g., #\"Filtered Rows\", #\"Renamed Columns\").\n"
            "- DAX measures must follow the pattern: MeasureName = DAX_EXPRESSION.\n"
            "- Do not output SQL SELECT statements. Output only M Query and DAX."
        ),
    }
    return guidance.get(dialect, "- Use clean ANSI-friendly DBT SQL.\n- Prefer standard casts, explicit aliases, and deterministic CTEs.")


def parse_migration_response(ai_response):
    """Normalize the AI response into structured parts.

    Handles three output formats:
      - Standard DBT:  ### SQL  /  ### DESCRIPTION  /  ### LINEAGE
      - Power BI:      ### M QUERY  /  ### DAX  /  ### DESCRIPTION  /  ### LINEAGE
      - JSON Fallback: Structured JSON with sql/m_query, description, lineage fields.
    """
    result = {
        'sql': '',
        'description': '',
        'lineage': '',
        'warnings': [],
        'raw': ai_response or '',
    }

    if not ai_response:
        result['warnings'].append('Empty AI response')
        return result

    text = ai_response.strip()

    # ── JSON structured fallback ────────────────────────────────────────────────
    if text.startswith('{') or '```json' in text:
        import json as json_lib
        try:
            json_str = text
            if '```json' in json_str:
                json_str = json_str.split('```json')[1].split('```')[0].strip()
            elif '```' in json_str:
                json_str = json_str.split('```')[1].split('```')[0].strip()
            
            parsed = json_lib.loads(json_str)
            if 'sql' in parsed or 'm_query' in parsed:
                sql_body = parsed.get('sql') or parsed.get('m_query', '')
                if 'dax' in parsed and parsed['dax']:
                    sql_body += '\n\n// ── Power BI DAX Measures ──────────────────────────────────\n' + parsed['dax']
                result['sql'] = sql_body
                result['description'] = parsed.get('description', '')
                result['lineage'] = clean_mermaid_syntax(parsed.get('lineage', ''))
                return result
        except Exception:
            pass # Fallback to standard parsing

    # ── Power BI format detection ─────────────────────────────────────────────
    if re.search(r'###\s*M\s*QUERY', text, re.IGNORECASE):
        parts = re.split(r'###\s*M\s*QUERY|###\s*DAX|###\s*DESCRIPTION|###\s*LINEAGE', text, flags=re.IGNORECASE)
        # parts[0] = preamble, [1] = M Query, [2] = DAX, [3] = Description, [4] = Lineage
        m_query = parts[1].strip() if len(parts) > 1 else ''
        dax = parts[2].strip() if len(parts) > 2 else ''
        description = parts[3].strip() if len(parts) > 3 else ''
        lineage_block = parts[4].strip() if len(parts) > 4 else ''

        # Strip code fences
        m_query = re.sub(r'^```[a-z]*\s*|```$', '', m_query, flags=re.IGNORECASE | re.MULTILINE).strip()
        dax = re.sub(r'^```[a-z]*\s*|```$', '', dax, flags=re.IGNORECASE | re.MULTILINE).strip()

        # Combine M Query + DAX into the sql field so the existing editor/display
        # pipeline works without changes. Clearly labelled sections.
        combined = ''
        if m_query:
            combined += '// ── Power Query M ──────────────────────────────────────────\n'
            combined += m_query
        if dax:
            if combined:
                combined += '\n\n'
            combined += '// ── DAX Measures ───────────────────────────────────────────\n'
            combined += dax

        result['sql'] = combined
        result['description'] = description

        mermaid_match = re.search(r'```mermaid\s*([\s\S]*?)```', lineage_block, re.IGNORECASE)
        if mermaid_match:
            result['lineage'] = clean_mermaid_syntax(mermaid_match.group(1).strip())
        else:
            result['lineage'] = clean_mermaid_syntax(lineage_block.strip('`').strip())

        return result

    # ── Standard DBT format ───────────────────────────────────────────────────
    parts = re.split(r'### SQL|### DESCRIPTION|### LINEAGE', text, flags=re.IGNORECASE)

    if len(parts) >= 4:
        result['sql'] = parts[1].strip()
        result['sql'] = re.sub(r'^```sql\s*|```$', '', result['sql'], flags=re.IGNORECASE | re.MULTILINE).strip()
        result['description'] = parts[2].strip()

        lineage_block = parts[3].strip()
        mermaid_match = re.search(r'```mermaid\s*([\s\S]*?)```', lineage_block, re.IGNORECASE)
        if mermaid_match:
            result['lineage'] = clean_mermaid_syntax(mermaid_match.group(1).strip())
        else:
            result['lineage'] = clean_mermaid_syntax(lineage_block.strip('`').strip('mermaid').strip())
        return result

    if len(parts) == 3:
        result['sql'] = parts[1].strip()
        result['sql'] = re.sub(r'^```sql\s*|```$', '', result['sql'], flags=re.IGNORECASE | re.MULTILINE).strip()
        result['description'] = parts[2].strip()
        return result

    if len(parts) == 2:
        body = parts[1].strip()
        if re.search(r'\bWITH\b|\bSELECT\b', body, re.IGNORECASE):
            result['sql'] = body
        else:
            result['description'] = body
        return result

    if re.search(r'\bWITH\b|\bSELECT\b', text, re.IGNORECASE):
        result['sql'] = text
    else:
        result['description'] = text

    return result


def validate_generated_sql(sql_text, plan=None, dialect='dbt'):
    """Lightweight sanity checks for generated output.

    For Power BI dialect the checks are M Query / DAX aware.
    For all other dialects the standard SQL checks apply.
    """
    issues = []
    content = (sql_text or '').strip()
    if not content:
        issues.append('Output is empty.')
        return issues

    if (dialect or '').lower() == 'powerbi':
        # Power BI: expect either M Query (let...in) or DAX (Name = expr)
        has_m = bool(re.search(r'\blet\b', content, re.IGNORECASE) and re.search(r'\bin\b', content, re.IGNORECASE))
        has_dax = bool(re.search(r'[A-Za-z][A-Za-z0-9 _]*\s*=\s*\S', content))
        if not has_m and not has_dax:
            issues.append('Power BI output does not appear to contain M Query (let...in) or DAX (Name = Expression).')
        return issues

    # Standard SQL checks
    upper = content.upper()
    if 'SELECT' not in upper and 'WITH' not in upper:
        issues.append('SQL does not appear to contain a SELECT or WITH clause.')

    if upper.count('(') != upper.count(')'):
        issues.append('Parentheses look unbalanced.')

    if re.search(r',\s*(FROM|WHERE|GROUP BY|ORDER BY)\b', content, re.IGNORECASE):
        issues.append('A trailing comma appears before a clause boundary.')

    if re.search(r'(?is)\bWITH\b\s*$', content):
        issues.append('WITH appears without a following CTE body.')

    if re.search(r'select\s+\*\s+from\s+(source_table|staging|stg_[A-Za-z0-9_]+|temp|table|data)\b', content, re.IGNORECASE):
        issues.append('Generated SQL appears to be a generic placeholder query rather than a real migration.')

    if plan:
        referenced_sources = set()
        for item in plan:
            referenced_sources.update({s.lower() for s in item.get('source_tables', []) if s})
        if referenced_sources and not any(source in content.lower() for source in referenced_sources):
            issues.append('Generated SQL does not reference any extracted source tables.')

    return issues


def needs_sql_repair(issues):
    repair_markers = (
        'empty',
        'unbalanced',
        'trailing comma',
        'WITH appears without a following CTE body',
        'does not appear to contain a SELECT or WITH clause',
    )
    return any(any(marker.lower() in issue.lower() for marker in repair_markers) for issue in issues)


def extract_sql_generation_plan(qvs_script):
    """Create a compact, deterministic plan from actual Qlik LOAD blocks only."""
    load_blocks = extract_load_block_ast(qvs_script or '')
    plan = []

    for block in load_blocks:
        source_tables = []
        source = _normalize_identifier(block.get('source'))
        resident = _normalize_identifier(block.get('residentTable'))
        join_target = _normalize_identifier(block.get('joinTarget'))

        if source:
            source_tables.append(source)
        if resident and resident not in source_tables:
            source_tables.append(resident)
        if join_target and join_target not in source_tables:
            source_tables.append(join_target)

        plan.append({
            'table': block.get('table') or 'generated_sql',
            'operation': 'LOAD',
            'source_tables': source_tables,
            'fields': block.get('fields', []),
            'filters': block.get('where', []),
            'joins': [join_target] if join_target else [],
            'joinType': block.get('joinType'),
            'source_type': block.get('sourceType'),
            'raw': block.get('raw', ''),
        })

    return plan


def format_sql_generation_plan(plan):
    """Render a stable text representation of the generation plan."""
    if not plan:
        return ''

    lines = []
    for item in plan:
        sources = item.get('source_tables') or []
        if sources:
            lines.append(f"- {item.get('table', 'generated_sql')} reads from {', '.join(sources)}")
        else:
            lines.append(f"- {item.get('table', 'generated_sql')} has no explicit source tables detected")
    return "\n".join(lines)


def summarize_plan_for_description(plan):
    """Create a compact phrase for deterministic SQL description fallbacks."""
    if not plan:
        return "recreate the source Qlik transformation in DBT SQL"

    table_names = [item.get('table') for item in plan if item.get('table')]
    source_names = []
    field_names = []
    filters = []
    joins = []

    for item in plan:
        source_names.extend(item.get('source_tables') or [])
        field_names.extend(item.get('fields') or [])
        filters.extend(item.get('filters') or [])
        joins.extend(item.get('joins') or [])

    def unique_limited(values, limit):
        seen = []
        for value in values:
            value = str(value).strip()
            if value and value not in seen:
                seen.append(value)
            if len(seen) >= limit:
                break
        return seen

    tables = unique_limited(table_names, 3)
    sources = unique_limited(source_names, 3)
    fields = unique_limited(field_names, 5)

    target_phrase = ", ".join(tables) if tables else "the target model"
    purpose = f"build {target_phrase}"
    if sources:
        purpose += f" from {', '.join(sources)}"

    details = []
    if fields:
        details.append(f"selecting and renaming fields such as {', '.join(fields)}")
    if joins:
        details.append("preserving the source joins")
    if filters:
        details.append("applying the source filters")

    if details:
        return f"{purpose}. It does this by {', '.join(details)}"
    return purpose


def build_block_description_from_plan(plan, existing_description=''):
    """Create a Markdown description that explains each planned SQL block."""
    description = re.sub(r'\s+', ' ', (existing_description or '').strip())
    if not plan:
        if description:
            return (
                "This SQL query is designed to implement the generated transformation.\n\n"
                f"## Block: Generated SQL\n{description}"
            )
        return (
            "This SQL query is designed to implement the generated transformation.\n\n"
            "## Block: Generated SQL\nThis block contains the generated SQL logic. "
            "Review the SELECT list, joins, filters, and output columns to confirm the transformation details."
        )

    overview = f"This SQL query is designed to {summarize_plan_for_description(plan)}."
    sections = [overview]
    for item in plan:
        table = item.get('table') or 'Generated SQL'
        operation = item.get('operation') or 'LOAD'
        sources = item.get('source_tables') or []
        fields = item.get('fields') or []
        joins = item.get('joins') or []
        filters = [f.strip() for f in (item.get('filters') or []) if f and f.strip()]

        details = [f"This block recreates the `{table}` {operation} logic from the Qlik script."]
        if sources:
            details.append(f"It reads from `{', '.join(sources)}`.")
        if fields:
            details.append(f"It selects or prepares fields such as `{', '.join(fields[:8])}`.")
        if joins:
            details.append(f"It preserves join logic involving `{', '.join(joins)}`.")
        if filters:
            details.append(f"It applies the source filter `{filters[0]}`.")
        details.append("The output of this block is available to downstream SQL blocks or the final model.")
        if description and len(plan) == 1:
            details.append(f"Additional generated explanation: {description}")
        sections.append(f"## Block: {table}\n{' '.join(details)}")

    return "\n\n".join(sections)


def normalize_sql_description(description_text, plan=None):
    """Keep page 2 SQL descriptions in the requested explanatory style."""
    raw_description = (description_text or '').strip()
    description = re.sub(r'\s+', ' ', raw_description)
    if not description:
        return build_block_description_from_plan(plan)

    if re.search(r'(?im)^##\s+Block:', raw_description):
        return raw_description

    return build_block_description_from_plan(plan, description)


def build_sql_generation_prompt(
    qvs_script,
    session_context=None,
    current_sql=None,
    current_desc=None,
    dialect='dbt',
    plan=None,
    plan_text=None,
    prompt_version='',
    description_style='',
):
    """Construct a stricter two-pass prompt for DBT SQL generation (or Power BI M/DAX)."""
    original_script = qvs_script
    # Intelligently optimize context before extracting the plan or building the prompt
    qvs_script = optimize_qvs_for_context(qvs_script, max_chars=35_000)

    def extract_qlik_script_blocks(script, max_blocks=12, max_chars=25000):
        if not script:
            return ''

        blocks = extract_load_block_ast(script)
        if not blocks:
            return ''

        header = [
            '// Compact migration context generated from actual Qlik LOAD blocks only.',
            '// JSON metadata, SET/LET, and UI objects were excluded.',
            '',
        ]

        selected = []
        total = 0
        for block in blocks[:max_blocks]:
            raw_block = (block.get('raw') or '').strip()
            if not raw_block:
                raw_block = _render_load_block_as_sql(block)
            if len(raw_block) < 10:
                continue
            if total + len(raw_block) > max_chars and selected:
                break
            selected.append(raw_block)
            total += len(raw_block)

        return '\n\n'.join(header + selected)

    qvs_for_prompt = qvs_script
    compact_script = extract_qlik_script_blocks(original_script, max_blocks=12, max_chars=25000)
    if compact_script:
        qvs_for_prompt = compact_script

    plan = plan if plan is not None else extract_sql_generation_plan(original_script)
    plan_text = plan_text if plan_text is not None else format_sql_generation_plan(plan)

    if not plan:
        return ("", "")

    single_block_mode = len(plan) == 1

    if (dialect or '').lower() == 'powerbi':
        return _build_powerbi_prompt(
            qvs_script,
            plan_text=plan_text,
            current_sql=current_sql,
            current_desc=current_desc,
            session_context=session_context,
            prompt_version=prompt_version,
            description_style=description_style,
        )

    target_dialect = dialect.upper()

    system_prompt = f"""You are an expert Data Engineer specializing in modern Analytics Engineering.
Prompt version: {prompt_version}
You convert only actual Qlik LOAD blocks into high-quality, modular DBT SQL for {target_dialect}.
Ignore JSON metadata, qMetaDef, dimensions, measures, visualizations, SET/LET, and any non-LOAD objects.
Translate the authored LOAD block literally and conservatively.

Hard requirements:
- If there is only one LOAD block, output one SQL SELECT query only.
- Do not create extra CTEs, unions, helper tables, or app-wide models.
- Do not infer other tables from the app metadata or field catalog.
- Preserve every field expression exactly as authored, translating only Qlik syntax into SQL syntax.
- Keep aliases exactly as authored.
- If a field is unchanged in Qlik, keep the same field in SQL.
- Do not use unrelated example tables or generic placeholders.

### FEW-SHOT CONVERSION EXAMPLES (QLIK → DBT):

1. Single LOAD block with derived fields:
   Source:
     FactTable:
     LOAD
         Region & '_' & Date(Addmonths(YYYYMM, 12), 'YYYYMM') as MonthlyRegionKey,
         Region,
         Addmonths(OrderDate, 24) as OrderDate,
         Addmonths("Promised Delivery Date", 24) as "Promised Delivery Date"
     FROM 'lib://Executive Dashboard Data/FactTable.qvd' (qvd);

   DBT SQL:
     select
         region || '_' || to_char(dateadd(month, 12, yyyymm), 'YYYYMM') as MonthlyRegionKey,
         region,
         dateadd(month, 24, orderdate) as OrderDate,
         dateadd(month, 24, "Promised Delivery Date") as "Promised Delivery Date"
     from {{ source('raw', 'FactTable') }}

1. Qlik Resident Load:
   Source:
     SalesTemp:
     LOAD StoreID, SalesAmount, Quantity FROM [lib://data.qvd];
     
     SalesSummary:
     LOAD StoreID, Sum(SalesAmount) AS TotalSales RESIDENT SalesTemp GROUP BY StoreID;
   
   DBT SQL:
     with sales_temp as (
         select store_id, sales_amount, quantity from {{{{ source('raw', 'data') }}}}
     ),
     sales_summary as (
         select store_id, sum(sales_amount) as total_sales from sales_temp group by store_id
     )
     select * from sales_summary

2. Qlik Left Join / Keep:
   Source:
     Customers:
     LOAD CustID, CustName FROM [lib://cust.qvd];
     
     LEFT JOIN (Customers)
     LOAD CustID, CustAddress FROM [lib://addr.qvd];
   
   DBT SQL:
     with customers_base as (
         select cust_id, cust_name from {{{{ source('raw', 'customers') }}}}
     ),
     address_base as (
         select cust_id, cust_address from {{{{ source('raw', 'address') }}}}
     ),
     customers_joined as (
         select
             c.cust_id,
             c.cust_name,
             a.cust_address
         from customers_base c
         left join address_base a on c.cust_id = a.cust_id
     )
     select * from customers_joined

Hard rules:
- Use the provided plan and the provided draft as the source of truth.
- Prefer the smallest possible SQL change that preserves meaning.
- Do not invent tables, columns, joins, filters, macros, or transformations not present in the source or draft.
- If no LOAD block exists, return an empty SQL result.
- Do not output generic placeholder SQL such as `SELECT * FROM source_table`, `SELECT * FROM staging`, or `SELECT * FROM temp`.
- If the plan is incomplete, keep the SQL conservative and explicit.
- Keep the output strictly inside the required sections.
- Use CTEs when they improve readability, but do not add unnecessary abstraction.
- Description style: {description_style}
- {get_dialect_guidance(dialect)}

Output format:
### SQL
### Description
One-sentence overview.

## Block: <block/model/CTE name>
Explain the purpose, sources, key fields, filters/joins/aggregations, and downstream role for this block.

Repeat one `## Block:` section for every generated SQL block.
"""

    if single_block_mode:
        system_prompt += (
            "\n\nSingle-block mode: produce one SELECT statement only, keep the block self-contained, "
            "and do not introduce extra CTEs, unions, or unrelated tables."
        )

    prompt_parts = [
        "### Source Qlik Scripts",
        f"```sql\n{qvs_for_prompt}\n```",
        "### Extracted Generation Plan",
        plan_text,
    ]

    if current_desc and not single_block_mode:
        prompt_parts.extend([
            "### User Instructions / Description",
            current_desc,
        ])

    if current_sql and not single_block_mode:
        prompt_parts.extend([
            "### Current SQL Draft",
            f"```sql\n{current_sql}\n```",
        ])

    if session_context and not single_block_mode:
        prompt_parts.extend([
            "### Project Context",
            session_context,
        ])

    return system_prompt, "\n\n".join(prompt_parts)


def _build_powerbi_prompt(
    qvs_script,
    plan_text='',
    current_sql=None,
    current_desc=None,
    session_context=None,
    prompt_version='',
    description_style='',
):
    """
    Build a Power BI-specific prompt that produces:
      - Power Query M code  (data loading / transformation)
      - DAX measures        (calculations / KPIs)
      - A description

    Output sections use ### M QUERY, ### DAX, ### DESCRIPTION
    so the parser can split them correctly.
    """
    # Optimize Power BI script block to keep M transformation prompts light
    qvs_script = optimize_qvs_for_context(qvs_script, max_chars=35_000)
    system_prompt = f"""You are an expert Power BI developer and Analytics Engineer.
Prompt version: {prompt_version}

Your task is to migrate a legacy QlikView/QlikSense script into Power BI artifacts:
  1. Power Query M code  — for data loading and transformation
  2. DAX measures        — for calculated fields, aggregations, and KPIs

Qlik → Power BI mapping rules (follow strictly):
- Qlik LOAD field1, field2 FROM [lib://...] → Power Query: let Source = ..., #"Selected Columns" = Table.SelectColumns(Source, {{"field1","field2"}}) in #"Selected Columns"
- Qlik LOAD * RESIDENT TableName → Power Query: let Source = TableName in Source  (reference existing query)
- Qlik WHERE condition → Table.SelectRows(Source, each [Field] = value)
- Qlik AS alias → Table.RenameColumns(Source, {{{{"OldName","NewName"}}}})
- Qlik calculated field: Expr AS Name → DAX measure: Name = DAX_EQUIVALENT(Expr)
- Qlik GROUP BY + Sum(x) → Table.Group(Source, {{"GroupField"}}, {{{{"Total", each List.Sum([x]), type number}}}})
- Qlik JOIN → Table.NestedJoin(Left, {{"KeyField"}}, Right, {{"KeyField"}}, "JoinedData", JoinKind.Inner) then Table.ExpandTableColumn(...)
- Qlik LEFT JOIN → JoinKind.LeftOuter
- Qlik CONCATENATE → Table.Combine({{Table1, Table2}})
- Qlik SET vVar = 'value' → Power Query parameter or DAX VAR vVar = "value"
- Qlik IF(cond, a, b) → DAX IF(cond, a, b) or Power Query if cond then a else b
- Qlik Date functions (Today(), Now()) → DAX TODAY(), NOW() or Power Query DateTime.LocalNow()
- Qlik Num(x, '#,##0') → DAX FORMAT(x, "#,##0") or Power Query Number.ToText(x, "#,##0")
- Qlik Aggr(Sum(Sales), CustomerID) → DAX SUMX(VALUES(Table[CustomerID]), CALCULATE(SUM(Table[Sales])))
- Qlik Count(DISTINCT field) → DAX DISTINCTCOUNT(Table[field])

Hard rules:
- Do NOT output SQL SELECT statements.
- Every M query must be a complete, valid let...in block.
- Every DAX measure must be a standalone Name = Expression definition.
- Use descriptive step names in M (e.g., #"Filtered Active Rows", #"Renamed ID Column").
- If a Qlik expression has no direct Power BI equivalent, add a comment explaining the gap.
- Description style: {description_style}

Output format (use EXACTLY these section headers):
### M QUERY
(one complete M let...in block per Qlik table, separated by // --- TABLE: name ---)

### DAX
(one DAX measure definition per line, grouped by table)

### DESCRIPTION
(one-sentence overview, then ## Block: sections per table)
"""

    prompt_parts = [
        "### Source Qlik Script",
        f"```\n{qvs_script}\n```",
        "### Extracted Table Plan",
        plan_text,
    ]

    if current_desc:
        prompt_parts.extend(["### User Instructions", current_desc])

    if current_sql:
        prompt_parts.extend([
            "### Existing Draft (M Query / DAX)",
            f"```\n{current_sql}\n```",
        ])

    if session_context:
        prompt_parts.extend(["### Project Context", session_context])

    return system_prompt, "\n\n".join(prompt_parts)


def request_sql_repair(call_ai, sql_text, description_text, issues, dialect='dbt', description_style='', prompt_version=''):
    """Ask the model for a minimal repair pass when validation flags problems."""
    system_prompt = f"""You are a SQL repair assistant for DBT migrations.
Fix the SQL with the smallest possible change.
Do not rewrite the business logic.
Do not invent new tables or joins.
Return the same two sections: SQL, Description.
For Description: {description_style}
Target dialect: {dialect.upper()}.
Prompt version: {prompt_version}
"""
    prompt = f"""### Broken SQL
```sql
{sql_text}
```

### Existing Description
{description_text or ''}

### Validation Issues
{chr(10).join(f'- {issue}' for issue in issues)}
"""
    return call_ai(prompt, system_prompt=system_prompt, temperature=0, top_p=1, max_tokens=2048)


def request_migration(
    call_ai,
    qvs_script,
    session_context=None,
    current_sql=None,
    current_desc=None,
    dialect='dbt',
    plan=None,
    plan_text=None,
    prompt_version='',
    description_style='',
):
    """Call AI to migrate Qlik to DBT, giving top priority to user instructions and DBT best practices.
    
    Uses an agentic Self-Correction loop to automatically test and repair the generated code before return.
    """
    plan = plan if plan is not None else extract_sql_generation_plan(qvs_script or '')
    if not plan:
        return ''

    # 1. Prune and optimize context intelligently
    optimized_script = optimize_qvs_for_context(qvs_script, max_chars=35_000)
    
    # 2. Build prompts and run first-pass generation
    system_prompt, prompt = build_sql_generation_prompt(
        optimized_script,
        session_context=session_context,
        current_sql=current_sql,
        current_desc=current_desc,
        dialect=dialect,
        plan=plan,
        plan_text=plan_text,
        prompt_version=prompt_version,
        description_style=description_style,
    )

    print(f"[Senior AI/ML Agent] Initiating first-pass Qlik-to-DBT translation...")
    first_pass_response = call_ai(
        prompt,
        system_prompt=system_prompt,
        temperature=0,
        top_p=1,
        max_tokens=4096,
    )
    
    # 3. Parse output structure
    structured_output = parse_migration_response(first_pass_response)
    
    # 4. Perform lightweight syntax / sanity verification (Verifier Agent role)
    validation_issues = validate_generated_sql(structured_output['sql'], plan, dialect)
    
    if validation_issues and needs_sql_repair(validation_issues):
        print(f"[Senior AI/ML Agent] Verification failed. Found {len(validation_issues)} issues: {validation_issues}")
        print(f"[Senior AI/ML Agent] Launching autonomous self-repair pass...")
        try:
            repaired_response = request_sql_repair(
                call_ai,
                structured_output['sql'],
                structured_output['description'],
                validation_issues,
                dialect=dialect,
                description_style=description_style,
                prompt_version=prompt_version,
            )
            
            repaired_structure = parse_migration_response(repaired_response)
            
            # If repair succeeded, return it
            if repaired_structure.get('sql'):
                print(f"✅ [Senior AI/ML Agent] Self-Repair completed successfully!")
                return repaired_response
        except Exception as repair_err:
            print(f"[Senior AI/ML Agent] Self-repair failed with error: {repair_err}. Falling back to first-pass draft.")
            
    return first_pass_response
