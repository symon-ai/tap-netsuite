"""REST/SuiteQL data source for OAuth 2.0 connections.

Each stream is read with one SuiteQL query built from suiteql_streams.json. Records are
keyed by catalog display name with SuiteQL values.
"""
import os
from collections import defaultdict

import requests
import singer

from .exceptions import SymonException
from .oauth import NetSuiteOAuthAuthorizationCodeTokenManager, resolve_account_id
from .suiteql import (
    MAX_PAGE_SIZE,
    SuiteQLClient,
    SuiteQLQuery,
    incremental_predicate,
    sql_literal,
    where_clause,
)

LOGGER = singer.get_logger()

# Keep IN lists below Oracle's 1,000-item limit.
SUBLIST_BATCH_SIZE = 500

# Rows sampled to discover custom columns; REST omits null fields, so one row is not enough.
CUSTOM_COLUMN_SAMPLE_SIZE = 200

# SuiteQL returns account-local time; the offset lets the Singer Transformer convert to UTC.
SUITEQL_DATETIME_FORMAT = 'YYYY-MM-DD"T"HH24:MI:SSTZH:TZM'


def _load_stream_metadata():
    schema_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'schemas')
    return singer.utils.load_json(os.path.join(schema_path, 'suiteql_streams.json'))


_RAW_STREAM_METADATA = _load_stream_metadata()
SUITEQL_STREAM_METADATA = {
    stream: value for stream, value in _RAW_STREAM_METADATA.items() if not stream.startswith('_')
}
# [SOAP line field, transactionline column, kind]; kind is column, ref, boolean or signed.
TRANSACTION_LINE_FIELDS = _RAW_STREAM_METADATA['_transactionLineFields']


def _is_line_type(line, line_type):
    has_item = (line.get('item') or {}).get('id') is not None
    if line_type == 'item':
        return has_item
    if line_type == 'expense':
        return not has_item
    return True


def _select_ref(select, id_key, name_key, column):
    """Select a reference's ID and display name; return a reader for the {'id', 'name'} pair."""
    select[id_key] = column
    select[name_key] = f'BUILTIN.DF({column})'
    return lambda row: {'id': row.get(id_key), 'name': row.get(name_key)}


class SuiteQLDataSource:
    def __init__(self,
                 object_definitions,
                 account=None,
                 client_id=None,
                 access_token=None,
                 client_secret=None,
                 refresh_token=None,
                 is_sandbox=False,
                 page_size=MAX_PAGE_SIZE,
                 on_oauth_tokens_refreshed=None):
        self.object_definitions = object_definitions
        self.account_id = resolve_account_id(account, is_sandbox)
        self.client_id = client_id
        self.access_token = access_token
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.page_size = page_size
        self.on_oauth_tokens_refreshed = on_oauth_tokens_refreshed

        self.token_manager = None
        self.client = None
        self._custom_columns_by_table = {}

    def connect(self):
        missing = [
            name for name, value in (
                ('account ID', self.account_id),
                ('client ID', self.client_id),
                ('client secret', self.client_secret),
                ('access token', self.access_token),
                ('refresh token', self.refresh_token)
            ) if not value
        ]
        if missing:
            raise SymonException(
                f'The NetSuite connection is missing the {", ".join(missing)}. '
                'Please reconnect and try again.',
                'netSuite.NetSuiteMissingOAuthConfig'
            )

        def tokens_refreshed(access_token, refresh_token):
            self.access_token = access_token
            self.refresh_token = refresh_token
            if self.on_oauth_tokens_refreshed:
                self.on_oauth_tokens_refreshed(access_token, refresh_token)

        self.token_manager = NetSuiteOAuthAuthorizationCodeTokenManager(
            account_id=self.account_id,
            client_id=self.client_id,
            client_secret=self.client_secret,
            refresh_token=self.refresh_token,
            access_token=self.access_token,
            on_tokens_refreshed=tokens_refreshed
        )
        self.client = SuiteQLClient(
            account_id=self.account_id,
            token_manager=self.token_manager,
            page_size=self.page_size
        )

    @staticmethod
    def display_names(catalog_entry):
        return list(catalog_entry['schema'].get('properties', {}))

    def stream_metadata(self, stream):
        try:
            return SUITEQL_STREAM_METADATA[stream]
        except KeyError:
            raise SymonException(
                f'The stream {stream} is not available over NetSuite REST web services.',
                'netSuite.NetSuiteStreamUnsupported'
            ) from None

    def query_stream(self, catalog_entry, start_date):
        stream = catalog_entry['stream']
        metadata = self.stream_metadata(stream)
        display_names = self.display_names(catalog_entry)
        plan = self._build_plan(stream, metadata, display_names, start_date)

        for page in self.client.iter_pages(plan['query']):
            yield self._assemble_page(page, plan)

    # ---------------------------------------------------------------- building the query

    def _build_plan(self, stream, metadata, display_names, start_date):
        """Build the stream's SuiteQL query and a reader for each catalog field.

        Example for Invoice selecting Status, Account and TranId:

            SELECT BUILTIN.DF(t.status) AS c0,
                   t.account AS c1, BUILTIN.DF(t.account) AS n1,
                   t.tranid AS c2,
                   t.id AS keycol
            FROM transaction t
            WHERE (t.recordtype = 'invoice')
            ORDER BY t.id ASC
        """
        alias = metadata['alias']
        field_types = {
            field['displayName']: field.get('type')
            for field in self.object_definitions[stream]
        }

        select = {}
        readers = {}
        lines = {}
        mainline = {}
        unsupported = []

        for index, display_name in enumerate(display_names):
            expression = metadata.get('fields', {}).get(display_name)
            if expression is None:
                unsupported.append(display_name)
                continue

            if expression['kind'] == 'transactionLines':
                # Fetched per page by a second query; see _fetch_lines.
                # lineType splits one transaction's lines across lists: 'item' lines have an
                # item, 'expense' lines (purchase order expenses) don't. Unset keeps every line.
                lines[display_name] = expression.get('lineType')
                continue
            if expression['kind'] == 'mainline':
                # Header department/class, read from the main-line row the line query returns.
                mainline[display_name] = expression['field']
                continue

            reader = self._plan_field(
                index, expression, field_types.get(display_name), metadata, select
            )
            if reader is None:
                unsupported.append(display_name)
            else:
                readers[display_name] = reader

        if unsupported:
            LOGGER.info('%s: fields without a SuiteQL mapping will be null: %s',
                        stream, ', '.join(sorted(unsupported)))

        where = list(metadata.get('where', []))
        if metadata.get('replication') and start_date:
            where.append(incremental_predicate(f'{alias}.{metadata["replication"]}', start_date))

        query = SuiteQLQuery(
            select=select,
            from_clause=f'{metadata["table"]} {alias}',
            key_column=f'{alias}.{metadata["keyColumn"]}',
            where=where
        )

        return {
            'query': query,
            'readers': readers,
            'lines': lines,
            'mainline': mainline,
            'unsupported': unsupported
        }

    def _plan_field(self, index, expression, field_type, metadata, select):
        """Add one field's SQL to select and return a function that reads it from a row.

        Output aliases use the field's position, so field 3 is read from c3 (and n3 for
        a reference's display name). Returns None for kinds with no SuiteQL mapping.
        """
        alias = metadata['alias']
        kind = expression['kind']
        value_key = f'c{index}'
        name_key = f'n{index}'

        if kind == 'column':
            # A column on the main table, optionally as display text or fixed-format datetime text:
            #   t.tranid AS c0 | BUILTIN.DF(t.status) AS c0 | TO_CHAR(t.createddate, ...) AS c0
            sql = f'{alias}.{expression["expr"]}'
            if expression.get('display'):
                sql = f'BUILTIN.DF({sql})'
            if field_type == 'datetime':
                sql = f"TO_CHAR({sql}, '{SUITEQL_DATETIME_FORMAT}')"
            select[value_key] = sql
            return lambda row: row.get(value_key)

        if kind == 'ref':
            # A reference, read as its ID plus NetSuite's display name:
            #   t.entity AS c3, BUILTIN.DF(t.entity) AS n3
            return _select_ref(select, value_key, name_key, f'{alias}.{expression["column"]}')

        if kind == 'customFields':
            # Account-specific columns with a prefix, found up front and selected one by one:
            #   t.custbody_region AS f5x0, t.custbody_tier AS f5x1
            _, select_columns, null_columns = self._custom_column_plan(
                metadata['table'], expression['prefix'], alias, metadata.get('where', []),
                metadata.get('recordTypes') or []
            )
            keys = {}
            for offset, column in enumerate(select_columns):
                keys[column] = f'f{index}x{offset}'
                select[keys[column]] = f'{alias}.{column}'

            def read_custom_fields(row):
                values = {column: row.get(key) for column, key in keys.items()
                          if row.get(key) is not None}
                for column in null_columns:
                    values.setdefault(column, None)
                return values or None

            return read_custom_fields

        return None

    # ---------------------------------------------------------------- building records

    def _assemble_page(self, rows, plan):
        """Turn one page of SuiteQL rows into records keyed by display name, in a single pass."""
        key_alias = plan['query'].key_alias
        lines_by_key, main_by_key = {}, {}
        if plan['lines'] or plan['mainline']:
            lines_by_key, main_by_key = self._fetch_lines(
                [row.get(key_alias) for row in rows], include_mainline=bool(plan['mainline']),
                include_items=bool(plan['lines']))

        records = []
        for row in rows:
            record = {name: read(row) for name, read in plan['readers'].items()}
            # str() because the key may be an int in one query and a str in the other.
            key = str(row.get(key_alias))
            lines = lines_by_key.get(key, [])
            for display_name, line_type in plan['lines'].items():
                record[display_name] = [line for line in lines if _is_line_type(line, line_type)]
            main_line = main_by_key.get(key, {})
            for display_name, field in plan['mainline'].items():
                record[display_name] = main_line.get(field)
            records.append(record)
        return records

    def _fetch_lines(self, keys, include_mainline=False, include_items=True):
        """Return ({key: [item lines]}, {key: main line}) for a page of transactions, keyed by SOAP line field.

            SELECT tl.transaction AS parenttxn, tl.mainline AS ismainline,
                   tl.item AS l0, BUILTIN.DF(tl.item) AS ln0, ...
            FROM transactionline tl
            WHERE (tl.transaction IN (101, 102, 103)) AND (tl.taxline = 'F') AND (tl.mainline = 'F')
            ORDER BY tl.transaction ASC, tl.id ASC

        SOAP's item lists hold neither the main line (the header) nor tax lines. The main
        line is only fetched, and returned separately, when header department/class is selected;
        without include_items, only the main line is fetched.
        Line IDs repeat across transactions, so pagination uses (transaction, id).
        """
        lines_by_key = defaultdict(list)
        main_by_key = {}
        keys = [key for key in keys if key is not None]
        if not keys:
            return lines_by_key, main_by_key

        tl = 'tl'
        select = {'parenttxn': f'{tl}.transaction', 'ismainline': f'{tl}.mainline'}
        line_filters = [f"{tl}.taxline = 'F'"]
        if not include_mainline:
            line_filters.append(f"{tl}.mainline = 'F'")
        elif not include_items:
            line_filters.append(f"{tl}.mainline = 'T'")
        readers = {}
        for index, (soap_name, column, kind) in enumerate(TRANSACTION_LINE_FIELDS):
            key = f'l{index}'
            if kind == 'ref':
                readers[soap_name] = _select_ref(select, key, f'ln{index}', f'{tl}.{column}')
            else:
                select[key] = f'{tl}.{column}'
                readers[soap_name] = lambda row, key=key: row.get(key)

        for start in range(0, len(keys), SUBLIST_BATCH_SIZE):
            batch = keys[start:start + SUBLIST_BATCH_SIZE]
            query = SuiteQLQuery(
                select=select,
                from_clause=f'transactionline {tl}',
                key_column=f'{tl}.transaction',
                tiebreak_column=f'{tl}.id',
                where=[f'{tl}.transaction IN ({", ".join(sql_literal(key) for key in batch)})'] + line_filters
            )
            for page in self.client.iter_pages(query):
                for row in page:
                    line = {name: read(row) for name, read in readers.items()}
                    if row.get('ismainline') == 'T':
                        main_by_key[str(row.get('parenttxn'))] = line
                    else:
                        lines_by_key[str(row.get('parenttxn'))].append(line)
        return lines_by_key, main_by_key

    # ---------------------------------------------------------------- custom fields

    def _sample_custom_column_keys(self, table, prefix, alias, where):
        try:
            rows = self.client.execute(
                f'SELECT * FROM {table} {alias}{where_clause(where)}',
                limit=CUSTOM_COLUMN_SAMPLE_SIZE
            )
        except SymonException as e:
            LOGGER.warning('Could not sample %s for custom fields: %s', table, e)
            return set()
        return {key for row in rows or [] for key in row if key.startswith(prefix)}

    def _custom_column_plan(self, table, prefix, alias, where, record_types=()):
        """Discover custom columns: sample for SELECT, metadata-only names emitted as null."""
        record_types = tuple(record_types or ())
        cache_key = (table, prefix, tuple(where), record_types)
        if cache_key in self._custom_columns_by_table:
            return self._custom_columns_by_table[cache_key]

        metadata_columns = set()
        for record_type in record_types:
            try:
                field_names = self.client.record_field_names(record_type)
            except (SymonException, requests.RequestException, ValueError) as e:
                LOGGER.warning('Could not read %s metadata for custom fields: %s', record_type, e)
                continue
            metadata_columns |= {name.lower() for name in field_names if name.lower().startswith(prefix)}

        sample_columns = self._sample_custom_column_keys(table, prefix, alias, where)
        unverified = metadata_columns - sample_columns
        plan = (
            sorted(metadata_columns | sample_columns),
            sorted(sample_columns),
            sorted(unverified),
        )
        self._custom_columns_by_table[cache_key] = plan
        return plan

    def _custom_columns(self, table, prefix, alias, where, record_types=()):
        """All known custom column names for this table (metadata union sample)."""
        return self._custom_column_plan(table, prefix, alias, where, record_types)[0]
