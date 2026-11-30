"""REST/SuiteQL data source for OAuth 2.0 connections.

Each stream is read with one SuiteQL query built from suiteql_streams.json. Records are
keyed by catalog display name with raw SuiteQL values; sync.py converts them to SOAP's format.
"""
import os
import re
from collections import defaultdict

import requests
import singer

from .exceptions import SymonException
from .oauth import NetSuiteOAuthAuthorizationCodeTokenManager, resolve_account_id
from .suiteql import (
    MAX_PAGE_SIZE, SuiteQLClient, SuiteQLQuery, incremental_predicate, sql_literal, where_clause
)

LOGGER = singer.get_logger()

BARE_IDENTIFIER = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

# Keep IN lists below Oracle's 1,000-item limit.
SUBLIST_BATCH_SIZE = 500

# Rows sampled to discover custom columns; REST omits null fields, so one row is not enough.
CUSTOM_COLUMN_SAMPLE_SIZE = 200

SUITEQL_DATETIME_FORMAT = 'YYYY-MM-DD HH24:MI:SS'

TRANSACTION_LINE_TABLE = 'transactionline'
TRANSACTION_LINE_ALIAS = 'tl'
MAINLINE_ALIAS = 'ml'


def _load_stream_metadata():
    schema_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'schemas')
    return singer.utils.load_json(os.path.join(schema_path, 'suiteql_streams.json'))


_RAW_STREAM_METADATA = _load_stream_metadata()
SUITEQL_STREAM_METADATA = {
    stream: value for stream, value in _RAW_STREAM_METADATA.items() if not stream.startswith('_')
}
# [SOAP line field, transactionline column, kind]; kind is column, ref, boolean or signed.
TRANSACTION_LINE_FIELDS = _RAW_STREAM_METADATA.get('_transactionLineFields', [])

def qualify(expression, alias):
    """Prefix a bare column with the table alias: 'entityid' -> 'c.entityid'."""
    return f'{alias}.{expression}' if BARE_IDENTIFIER.match(expression) else expression


def _select_ref(select, id_key, name_key, column, name_sql=None):
    """Select a reference's ID and display name; return a reader for the {'id', 'name'} pair."""
    select[id_key] = column
    select[name_key] = name_sql or f'BUILTIN.DF({column})'
    return lambda row: {'id': row.get(id_key), 'name': row.get(name_key)}


def _left_join(table, join_alias, on):
    return f'LEFT JOIN {table} {join_alias} ON {on}'


class SuiteQLDataSource:
    def __init__(self,
                 object_definitions,
                 account=None,
                 client_id=None,
                 access_token=None,
                 client_secret=None,
                 refresh_token=None,
                 is_sandbox=False,
                 page_size=MAX_PAGE_SIZE):
        self.object_definitions = object_definitions
        self.account_id = resolve_account_id(account, is_sandbox)
        self.client_id = client_id
        self.access_token = access_token
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.page_size = page_size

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

        self.token_manager = NetSuiteOAuthAuthorizationCodeTokenManager(
            account_id=self.account_id,
            client_id=self.client_id,
            client_secret=self.client_secret,
            refresh_token=self.refresh_token,
            access_token=self.access_token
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

        Example for Invoice selecting Status, Account and Department:

            SELECT BUILTIN.DF(t.status) AS c0,
                   t.account AS c1, BUILTIN.DF(t.account) AS n1,
                   ml.department AS c2, BUILTIN.DF(ml.department) AS n2,
                   t.id AS keycol
            FROM transaction t
            LEFT JOIN transactionline ml ON ml.transaction = t.id AND ml.mainline = 'T'
            WHERE (t.recordtype = 'invoice')
            ORDER BY t.id ASC
        """
        alias = metadata['alias']
        field_types = {
            field['displayName']: field.get('type')
            for field in self.object_definitions[stream]
        }

        select = {}
        joins = []
        readers = {}
        lines = {}
        unsupported = []

        for index, display_name in enumerate(display_names):
            expression = metadata.get('fields', {}).get(display_name)
            if expression is None:
                unsupported.append(display_name)
                continue

            if expression['kind'] == 'transactionLines':
                # Fetched per page by a second query; see _fetch_lines.
                lines[display_name] = expression.get('wrapper', 'line')
                continue

            reader = self._plan_field(
                index, expression, field_types.get(display_name), metadata, select, joins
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
            predicate = incremental_predicate(qualify(metadata['replication'], alias), start_date)
            if predicate:
                where.append(predicate)

        query = SuiteQLQuery(
            select=select,
            from_clause=' '.join([f'{metadata["table"]} {alias}'] + joins),
            key_column=qualify(metadata['keyColumn'], alias),
            where=where
        )

        return {
            'query': query,
            'readers': readers,
            'lines': lines,
            'unsupported': unsupported
        }

    def _plan_field(self, index, expression, field_type, metadata, select, joins):
        """Add one field's SQL to select/joins and return a function that reads it from a row.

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
            sql = qualify(expression['expr'], alias)
            if expression.get('display'):
                sql = f'BUILTIN.DF({sql})'
            if field_type == 'datetime':
                sql = f"TO_CHAR({sql}, '{SUITEQL_DATETIME_FORMAT}')"
            select[value_key] = sql
            return lambda row: row.get(value_key)

        if kind in ('ref', 'mainlineRef'):
            # A reference, read as its ID plus NetSuite's display name:
            #   t.entity AS c3, BUILTIN.DF(t.entity) AS n3
            # Header department/class/location live on the transaction's main line instead:
            #   ml.class AS c3, BUILTIN.DF(ml.class) AS n3
            #   ... LEFT JOIN transactionline ml ON ml.transaction = t.id AND ml.mainline = 'T'
            # With "table", the name comes from that table rather than BUILTIN.DF:
            #   i.currency AS c3, r3.name AS n3 ... LEFT JOIN currency r3 ON r3.id = i.currency
            if kind == 'mainlineRef':
                column = f'{MAINLINE_ALIAS}.{expression["column"]}'
                mainline_join = _left_join(
                    TRANSACTION_LINE_TABLE, MAINLINE_ALIAS,
                    f"{MAINLINE_ALIAS}.transaction = {alias}.id AND {MAINLINE_ALIAS}.mainline = 'T'"
                )
                if mainline_join not in joins:
                    joins.append(mainline_join)
            else:
                column = f'{alias}.{expression["column"]}'

            name_sql = None
            if 'table' in expression:
                join_alias = f'r{index}'
                joins.append(_left_join(expression['table'], join_alias, f'{join_alias}.id = {column}'))
                name_sql = f'{join_alias}.{expression["nameColumn"]}'
            return _select_ref(select, value_key, name_key, column, name_sql)

        if kind == 'customFields':
            # Account-specific columns with a prefix, found up front and selected one by one:
            #   t.custbody_region AS f5x0, t.custbody_tier AS f5x1
            columns = self._custom_columns(
                metadata['table'], expression['prefix'], alias, metadata.get('where', []),
                metadata.get('recordTypes') or metadata.get('recordType')
            )
            keys = {}
            for offset, column in enumerate(columns):
                keys[column] = f'f{index}x{offset}'
                select[keys[column]] = f'{alias}.{column}'

            return lambda row: {column: row.get(key) for column, key in keys.items()
                                if row.get(key) is not None}

        return None

    # ---------------------------------------------------------------- building records

    def _assemble_page(self, rows, plan):
        """Turn one page of SuiteQL rows into records keyed by display name, in a single pass."""
        key_alias = plan['query'].key_alias
        lines_by_key = {}
        if plan['lines']:
            lines_by_key = self._fetch_lines([row.get(key_alias) for row in rows])

        records = []
        for row in rows:
            record = {name: read(row) for name, read in plan['readers'].items()}
            # str() because the key may be an int in one query and a str in the other.
            lines = lines_by_key.get(str(row.get(key_alias)), [])
            for display_name in plan['lines']:
                record[display_name] = lines
            records.append(record)
        return records

    def _fetch_lines(self, keys):
        """Return {transaction key: [line keyed by SOAP line field]} for a page of transactions.

            SELECT tl.transaction AS parenttxn, tl.item AS l0, BUILTIN.DF(tl.item) AS ln0, ...
            FROM transactionline tl
            WHERE (tl.transaction IN (101, 102, 103))
            ORDER BY tl.transaction ASC, tl.id ASC

        Line IDs repeat across transactions, so pagination uses (transaction, id).
        """
        lines_by_key = defaultdict(list)
        keys = [key for key in keys if key is not None]
        if not keys or not TRANSACTION_LINE_FIELDS:
            return lines_by_key

        tl = TRANSACTION_LINE_ALIAS
        select = {'parenttxn': f'{tl}.transaction'}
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
                from_clause=f'{TRANSACTION_LINE_TABLE} {tl}',
                key_column=f'{tl}.transaction',
                tiebreak_column=f'{tl}.id',
                where=[f'{tl}.transaction IN ({", ".join(sql_literal(key) for key in batch)})']
            )
            for page in self.client.iter_pages(query):
                for row in page:
                    line = {name: read(row) for name, read in readers.items()}
                    lines_by_key[str(row.get('parenttxn'))].append(line)
        return lines_by_key

    # ---------------------------------------------------------------- custom fields

    def _custom_columns(self, table, prefix, alias, where, record_types=None):
        """Find account-specific custom columns (e.g. custbody_*), cached per table.

        Two sources, merged: columns seen in a sample of rows, plus columns the REST record
        metadata defines (catches fields that are null in every sampled row). record_types
        is one REST record type or a list; the item table spans several.
        """
        if isinstance(record_types, str):
            record_types = [record_types]
        record_types = tuple(record_types or ())
        cache_key = (table, prefix, tuple(where), record_types)
        if cache_key in self._custom_columns_by_table:
            return self._custom_columns_by_table[cache_key]

        columns = set()
        try:
            rows = self.client.execute(f'SELECT * FROM {table} {alias}{where_clause(where)}',
                                       limit=CUSTOM_COLUMN_SAMPLE_SIZE)
            columns = {key for row in rows or [] for key in row if key.startswith(prefix)}
        except SymonException as e:
            LOGGER.warning('Could not sample %s for custom fields: %s', table, e)

        for record_type in record_types:
            try:
                field_names = self.client.record_field_names(record_type)
            except (SymonException, requests.RequestException, ValueError) as e:
                LOGGER.warning('Could not read %s metadata for custom fields: %s', record_type, e)
                continue
            columns |= {name.lower() for name in field_names if name.lower().startswith(prefix)}

        columns = sorted(columns)
        self._custom_columns_by_table[cache_key] = columns
        return columns
