"""Run SuiteQL queries over NetSuite's REST API, one page at a time."""
import re
import time

import requests
import singer
import singer.utils as singer_utils

from .exceptions import SymonException
from .oauth import service_base_url

LOGGER = singer.get_logger()

QUERY_PATH = '/services/rest/query/v1/suiteql'
METADATA_CATALOG_PATH = '/services/rest/record/v1/metadata-catalog'

# NetSuite allows up to 1,000 rows per response.
MAX_PAGE_SIZE = 1000

# Slightly above NetSuite's 300-second server limit so its error response arrives first.
REQUEST_TIMEOUT_SECONDS = 330

# NetSuite caps concurrent requests per account (shared with every other integration),
# so requests are spaced out rather than sent back to back.
REQUEST_INTERVAL_SECONDS = 1


def sql_literal(value):
    """Numbers go in bare (1000); anything else is quoted with ' doubled ('O''Brien')."""
    try:
        return str(int(value))
    except (TypeError, ValueError):
        escaped = str(value).replace("'", "''")
        return f"'{escaped}'"


def where_clause(predicates):
    """' WHERE (a) AND (b)', or '' with no predicates. Parenthesized so an OR can't leak."""
    if not predicates:
        return ''
    return ' WHERE ' + ' AND '.join(f'({predicate})' for predicate in predicates)


def incremental_predicate(column, start_date):
    """Last-modified filter with an explicit UTC offset, since columns are in account-local time."""
    if not start_date:
        return None
    timestamp = singer_utils.strptime_to_utc(str(start_date)).strftime('%Y-%m-%d %H:%M:%S')
    return f"{column} >= TO_TIMESTAMP_TZ('{timestamp} +00:00', 'YYYY-MM-DD HH24:MI:SS TZH:TZM')"


class SuiteQLQuery:
    """A SELECT that can be rendered page by page.

    `select` maps an output alias to a SQL expression, e.g. {'c0': 'c.entityid'}.
    Pages are read with keyset pagination: each page asks for rows with a key greater
    than the last key read, rather than using OFFSET (slow, and capped at 100,000 rows).

        SELECT c.entityid AS c0, c.id AS keycol
        FROM customer c
        WHERE (c.id > 1000)
        ORDER BY c.id ASC
    """

    KEY_ALIAS = 'keycol'
    TIEBREAK_ALIAS = 'tiebreakcol'

    def __init__(self, select, from_clause, key_column='id', where=None, tiebreak_column=None):
        self.select = dict(select)
        self.from_clause = from_clause
        self.key_column = key_column
        self.key_alias = self.KEY_ALIAS
        # For keys that aren't unique on their own, e.g. transactionline.transaction.
        self.tiebreak_column = tiebreak_column
        self.where = list(where or [])

        # Always select the key so the last row of a page says where the next page starts.
        self.select.setdefault(self.key_alias, key_column)
        if tiebreak_column:
            self.select.setdefault(self.TIEBREAK_ALIAS, tiebreak_column)

    def next_key(self, row):
        """The key to continue after, or None if the row doesn't have it."""
        key = row.get(self.key_alias)
        if not self.tiebreak_column:
            return key
        tiebreak = row.get(self.TIEBREAK_ALIAS)
        if key is None or tiebreak is None:
            return None
        return (key, tiebreak)

    def render(self, after_key=None):
        predicates = list(self.where)

        if after_key is not None and self.tiebreak_column:
            # Later key, or same key and later tiebreak:
            #   (tl.transaction > 102 OR (tl.transaction = 102 AND tl.id > 7))
            key, tiebreak = (sql_literal(part) for part in after_key)
            predicates.append(f'{self.key_column} > {key} OR '
                              f'({self.key_column} = {key} AND {self.tiebreak_column} > {tiebreak})')
        elif after_key is not None:
            predicates.append(f'{self.key_column} > {sql_literal(after_key)}')

        columns = ', '.join(
            expression if expression == alias else f'{expression} AS {alias}'
            for alias, expression in self.select.items()
        )
        sql = f'SELECT {columns} FROM {self.from_clause}{where_clause(predicates)}'
        # Must match the pagination predicate, or pages would skip or repeat rows.
        sql += f' ORDER BY {self.key_column} ASC'
        if self.tiebreak_column:
            sql += f', {self.tiebreak_column} ASC'
        return sql


class SuiteQLClient:
    def __init__(self, account_id, token_manager, session=None, page_size=MAX_PAGE_SIZE):
        self.account_id = account_id
        self.token_manager = token_manager
        self.session = session or requests.Session()
        self.page_size = min(page_size, MAX_PAGE_SIZE)
        self._last_request_at = None

    def execute(self, sql, limit=None):
        """Run one query and return its first page of rows."""
        try:
            response = self._request(
                self.session.post, QUERY_PATH,
                {'Content-Type': 'application/json', 'Prefer': 'transient'},
                # offset stays 0; paging is done in the WHERE clause (see SuiteQLQuery).
                params={'limit': min(limit or self.page_size, MAX_PAGE_SIZE), 'offset': 0},
                json={'q': sql}
            )
        except requests.exceptions.Timeout as e:
            raise SymonException(
                'The NetSuite query timed out. Narrowing the import start date usually resolves '
                'this by reducing the amount of data scanned.',
                'netSuite.NetSuiteQueryTimeout'
            ) from e

        if response.status_code == 200:
            return response.json().get('items') or []
        raise self._query_error(response, sql)

    def iter_pages(self, query):
        """Yield every page of a query until NetSuite runs out of rows."""
        after_key = None
        while True:
            sql = query.render(after_key=after_key)
            LOGGER.debug('SuiteQL: %s', sql)
            items = self.execute(sql)
            if not items:
                return
            yield items

            # A short page means there's nothing left.
            if len(items) < self.page_size:
                return

            after_key = query.next_key(items[-1])
            if after_key is None:
                raise SymonException(
                    f'NetSuite returned a page without the {query.key_alias} pagination column, '
                    'so the remaining rows could not be read.',
                    'netSuite.NetSuiteQueryFailed'
                )

    def record_field_names(self, record_type):
        """Every field NetSuite defines for a REST record type, including custom fields."""
        # JSON Schema lists each field under "properties", whether or not any row has a value.
        response = self._request(self.session.get, f'{METADATA_CATALOG_PATH}/{record_type}',
                                 {'Accept': 'application/schema+json'})
        if response.status_code != 200:
            raise SymonException(
                f'NetSuite returned {response.status_code} for the {record_type} record metadata.',
                'netSuite.NetSuiteQueryFailed'
            )
        return list((response.json().get('properties') or {}).keys())

    def _request(self, send, path, headers, **kwargs):
        """Send one request with `send` (session.post or session.get) and return the response.

        Failures are not retried here; the app retries the whole import. The one exception
        is a 401: the cached access token may have been revoked, so refresh it and resend once.
        """
        for attempt in (1, 2):
            self._wait_for_turn()
            response = send(
                f'{service_base_url(self.account_id)}{path}',
                headers={'Authorization': f'Bearer {self.token_manager.access_token()}', **headers},
                timeout=REQUEST_TIMEOUT_SECONDS,
                **kwargs
            )
            if response.status_code != 401 or attempt == 2:
                return response
            self.token_manager.invalidate()

    def _wait_for_turn(self):
        """Sleep until REQUEST_INTERVAL_SECONDS have passed since the previous request."""
        if self._last_request_at is not None:
            remaining = REQUEST_INTERVAL_SECONDS - (time.monotonic() - self._last_request_at)
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_at = time.monotonic()

    @staticmethod
    def _query_error(response, sql):
        """Turn a failed response into the exception shown to the user."""
        try:
            body = response.json()
        except ValueError:
            body = {}
        error_items = body.get('o:errorDetails') or []
        detail = '; '.join(filter(None, (item.get('detail') for item in error_items))) or body.get('detail', '')
        error_codes = ', '.join(dict.fromkeys(filter(None, (item.get('o:errorCode') for item in error_items))))
        status = response.status_code
        LOGGER.error('SuiteQL request failed (%s %s): %s | query: %s', status, error_codes, detail, sql)

        if status == 401:
            return SymonException(
                'NetSuite rejected the access token. Please reconnect and try again.',
                'netSuite.NetSuiteOAuthFailed'
            )
        # Name the tables (and transaction type) so the user knows which records to look at.
        tables = ', '.join(dict.fromkeys(re.findall(r'\b(?:FROM|JOIN)\s+(\w+)', sql, re.IGNORECASE)))
        record_types = ', '.join(dict.fromkeys(re.findall(r"recordtype\s*=\s*'(\w+)'", sql, re.IGNORECASE)))
        if record_types:
            tables = f'{tables} ({record_types})'
        reported = f' NetSuite reported: {detail}' if detail else ''
        if error_codes:
            reported += f' (NetSuite error code: {error_codes})'

        if status == 403:
            code = 'netSuite.NetSuiteInsufficientPermissions'
            message = (f'The NetSuite role mapped to this integration does not have access to: {tables}. '
                       'Grant the role permission to these records (and REST Web Services), '
                       'or deselect the affected columns.')
        elif status == 429:
            code = 'netSuite.NetSuiteConcurrencyLimitExceeded'
            message = ('NetSuite rejected the request because too many requests are running on this '
                       'account at once. Wait for other imports or integrations using this NetSuite '
                       'account to finish and try again, or raise the limit under Setup > Integration > '
                       'Integration Management > Integration Governance.')
        elif status == 400:
            # Usually a selected field the role can't read, or one the account doesn't have.
            code = 'netSuite.NetSuiteInvalidQuery'
            message = (f'NetSuite could not read a selected field from: {tables}. Check that the integration '
                       'role has access to these records and fields, or deselect the affected columns.')
        elif status >= 500:
            # NetSuite also answers 500 for a column that doesn't exist, rather than a 400.
            code = 'netSuite.NetSuiteQueryFailed'
            message = (f'NetSuite had an internal error ({status}) while reading from: {tables}. This is '
                       'usually caused by one of the selected columns; deselecting recently added or custom '
                       'columns for this table may resolve it.')
        else:
            code = 'netSuite.NetSuiteQueryFailed'
            message = f'NetSuite returned an unexpected error ({status}) while reading from: {tables}.'

        # The details are kept out of the message but saved to the error file for support.
        return SymonException(message + reported, code, {
            'status': status, 'tables': tables, 'netSuiteErrorCodes': error_codes,
            'netSuiteDetail': detail, 'query': sql
        })
