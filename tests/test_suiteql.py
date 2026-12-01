import unittest
from unittest import mock

import requests
from singer import Transformer

from tap_netsuite import sync
from tap_netsuite.netsuite import AUTH_METHOD_OAUTH2, NS_OBJECT_DEFINITIONS, suiteql_datasource
from tap_netsuite.netsuite.exceptions import SymonException
from tap_netsuite.netsuite.suiteql import SuiteQLClient, SuiteQLQuery, incremental_predicate
from tap_netsuite.netsuite.suiteql_datasource import (
    TRANSACTION_LINE_FIELDS,
    SuiteQLDataSource,
)


def response(status_code, body=None):
    resp = mock.Mock()
    resp.status_code = status_code
    resp.json.return_value = body or {}
    return resp


class FakeTokenManager:
    def __init__(self):
        self.invalidations = 0

    def access_token(self):
        return 'token'

    def invalidate(self):
        self.invalidations += 1


class TestSuiteQLQuery(unittest.TestCase):
    def test_single_key_render(self):
        query = SuiteQLQuery(select={'c0': 't.name'}, from_clause='customer t', key_column='t.id')
        self.assertEqual(
            query.render(after_key=5),
            'SELECT t.name AS c0, t.id AS keycol FROM customer t WHERE (t.id > 5) ORDER BY t.id ASC'
        )

    def test_composite_key_render(self):
        query = SuiteQLQuery(
            select={},
            from_clause='transactionline tl',
            key_column='tl.transaction',
            tiebreak_column='tl.id',
            where=["tl.mainline = 'F'"]
        )
        sql = query.render(after_key=(10, 3))
        self.assertIn("(tl.mainline = 'F') AND "
                      "(tl.transaction > 10 OR (tl.transaction = 10 AND tl.id > 3))", sql)
        self.assertTrue(sql.endswith('ORDER BY tl.transaction ASC, tl.id ASC'))

    def test_composite_next_key(self):
        query = SuiteQLQuery(select={}, from_clause='x', key_column='a', tiebreak_column='b')
        self.assertEqual(query.next_key({'keycol': 1, 'tiebreakcol': 2}), (1, 2))
        self.assertIsNone(query.next_key({'keycol': 1}))


class TestIncrementalPredicate(unittest.TestCase):
    def test_utc(self):
        self.assertEqual(
            incremental_predicate('c.lastmodifieddate', '2024-01-01T00:00:00Z'),
            "c.lastmodifieddate >= TO_TIMESTAMP_TZ('2024-01-01 00:00:00 +00:00', 'YYYY-MM-DD HH24:MI:SS TZH:TZM')"
        )

    def test_negative_offset_converted_to_utc(self):
        self.assertIn("'2024-01-01 05:00:00 +00:00'",
                      incremental_predicate('d', '2024-01-01T00:00:00-05:00'))

    def test_positive_offset_and_fraction(self):
        self.assertIn("'2023-12-31 22:00:00 +00:00'",
                      incremental_predicate('d', '2024-01-01T00:00:00.123+02:00'))

    def test_empty(self):
        self.assertIsNone(incremental_predicate('d', None))


class TestSuiteQLClientRequests(unittest.TestCase):
    def setUp(self):
        self.session = mock.Mock()
        self.tokens = FakeTokenManager()
        self.client = SuiteQLClient('123', self.tokens, session=self.session)

    def test_401_refreshes_token_once(self):
        self.session.post.side_effect = [response(401), response(200, {'items': [1]})]
        self.assertEqual(self.client.execute('SELECT 1'), [1])
        self.assertEqual(self.tokens.invalidations, 1)

    def test_second_401_fails(self):
        self.session.post.side_effect = [response(401), response(401)]
        with self.assertRaises(SymonException) as raised:
            self.client.execute('SELECT 1')
        self.assertEqual(raised.exception.code, 'netSuite.NetSuiteOAuthFailed')

    def test_metadata_401_refreshes_token_once(self):
        self.session.get.side_effect = [response(401), response(200, {'properties': {'custentity_a': {}}})]
        self.assertEqual(self.client.record_field_names('customer'), ['custentity_a'])
        self.assertEqual(self.tokens.invalidations, 1)
        self.assertEqual(self.session.get.call_count, 2)

    def test_metadata_second_401_fails_without_another_retry(self):
        self.session.get.side_effect = [response(401), response(401)]
        with self.assertRaises(SymonException):
            self.client.record_field_names('customer')
        self.assertEqual(self.session.get.call_count, 2)

    def test_server_error_not_retried(self):
        self.session.post.side_effect = [response(503)]
        with self.assertRaises(SymonException):
            self.client.execute('SELECT 1')
        self.assertEqual(self.session.post.call_count, 1)

    def test_rate_limit_not_retried(self):
        self.session.post.side_effect = [response(429, {'o:errorDetails': [
            {'detail': 'Concurrent request limit exceeded. Request blocked.'}]})]
        with self.assertRaises(SymonException) as raised:
            self.client.execute('SELECT 1')
        self.assertEqual(self.session.post.call_count, 1)
        self.assertEqual(raised.exception.code, 'netSuite.NetSuiteConcurrencyLimitExceeded')
        self.assertIn('Integration Governance', str(raised.exception))
        self.assertIn('Concurrent request limit exceeded', str(raised.exception))

    def test_timeout_not_retried(self):
        self.session.post.side_effect = [requests.exceptions.Timeout()]
        with self.assertRaises(SymonException) as raised:
            self.client.execute('SELECT 1')
        self.assertEqual(raised.exception.code, 'netSuite.NetSuiteQueryTimeout')
        self.assertEqual(self.session.post.call_count, 1)

    def test_iter_pages_uses_composite_key(self):
        page_one = [{'keycol': 1, 'tiebreakcol': 1}, {'keycol': 2, 'tiebreakcol': 1}]
        page_two = [{'keycol': 2, 'tiebreakcol': 2}]
        self.session.post.side_effect = [response(200, {'items': page_one}),
                                         response(200, {'items': page_two})]
        self.client.page_size = 2
        query = SuiteQLQuery(select={}, from_clause='x', key_column='a', tiebreak_column='b')

        pages = list(self.client.iter_pages(query))

        self.assertEqual(pages, [page_one, page_two])
        second_sql = self.session.post.call_args_list[1].kwargs['json']['q']
        self.assertIn('(a > 2 OR (a = 2 AND b > 1))', second_sql)


@mock.patch('tap_netsuite.netsuite.suiteql.time')
class TestRequestSpacing(unittest.TestCase):
    def setUp(self):
        self.session = mock.Mock()
        self.session.post.return_value = response(200, {'items': []})
        self.session.get.return_value = response(200, {'properties': {}})
        self.client = SuiteQLClient('123', FakeTokenManager(), session=self.session)

    def test_first_request_sent_immediately(self, fake_time):
        fake_time.monotonic.return_value = 100.0
        self.client.execute('SELECT 1')
        fake_time.sleep.assert_not_called()

    def test_back_to_back_requests_wait_one_second(self, fake_time):
        fake_time.monotonic.side_effect = [100.0, 100.25, 101.0]
        self.client.execute('SELECT 1')
        self.client.execute('SELECT 2')
        fake_time.sleep.assert_called_once_with(0.75)

    def test_no_wait_when_a_second_has_already_passed(self, fake_time):
        fake_time.monotonic.side_effect = [100.0, 102.0, 102.0]
        self.client.execute('SELECT 1')
        self.client.execute('SELECT 2')
        fake_time.sleep.assert_not_called()

    def test_metadata_and_token_retry_requests_are_spaced(self, fake_time):
        fake_time.monotonic.return_value = 100.0
        self.session.post.side_effect = [response(401), response(200, {'items': []})]
        self.client.record_field_names('invoice')
        self.client.execute('SELECT 1')
        self.assertEqual(fake_time.sleep.call_count, 2)


class TestTransactionLines(unittest.TestCase):
    def test_lines_attached_in_soap_shape(self):
        source = SuiteQLDataSource({}, account='123')
        index = {soap_name: i for i, (soap_name, _, _) in enumerate(TRANSACTION_LINE_FIELDS)}
        row = {'parenttxn': 10, f'l{index["item"]}': 7, f'ln{index["item"]}': 'Widget',
               f'l{index["amount"]}': -25.0, f'l{index["isClosed"]}': 'T'}
        source.client = mock.Mock()
        source.client.iter_pages.return_value = [[row]]
        plan = {'query': SuiteQLQuery(select={}, from_clause='transaction t', key_column='t.id'),
                'readers': {}, 'lines': {'ItemList': 'item'}, 'mainline': {}}

        records = source._assemble_page([{'keycol': 10}, {'keycol': 11}], plan)

        expression = {'kind': 'transactionLines', 'wrapper': 'item'}
        line = sync.soap_value(expression, records[0]['ItemList'], line_sign=-1)['item'][0]
        self.assertEqual(line['item']['internalId'], '7')
        self.assertEqual(line['item']['name'], 'Widget')
        self.assertEqual(line['amount'], 25.0)
        self.assertIs(line['isClosed'], True)
        self.assertIsNone(sync.soap_value(expression, records[1]['ItemList']))
        query = source.client.iter_pages.call_args.args[0]
        self.assertEqual(query.tiebreak_column, 'tl.id')

    def page_plan(self, lines, mainline):
        return {'query': SuiteQLQuery(select={}, from_clause='transaction t', key_column='t.id'),
                'readers': {}, 'lines': lines, 'mainline': mainline}

    def line_row(self, transaction, is_main, item=None, department=None):
        index = {soap_name: i for i, (soap_name, _, _) in enumerate(TRANSACTION_LINE_FIELDS)}
        return {'parenttxn': transaction, 'ismainline': is_main,
                f'l{index["item"]}': item, f'ln{index["item"]}': None if item is None else f'Item {item}',
                f'l{index["department"]}': department,
                f'ln{index["department"]}': None if department is None else f'Dept {department}'}

    def test_item_lines_exclude_main_and_tax_lines(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.iter_pages.return_value = [[self.line_row(10, 'F', item=7)]]

        source._assemble_page([{'keycol': 10}], self.page_plan({'ItemList': 'item'}, {}))

        sql = source.client.iter_pages.call_args.args[0].render()
        self.assertIn("(tl.taxline = 'F')", sql)
        self.assertIn("(tl.mainline = 'F')", sql)

    def test_department_read_from_main_line_and_kept_out_of_item_lines(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.iter_pages.return_value = [[
            self.line_row(10, 'T', department=3), self.line_row(10, 'F', item=7, department=4)]]

        records = source._assemble_page(
            [{'keycol': 10}, {'keycol': 11}],
            self.page_plan({'ItemList': 'item'}, {'Department': 'department'}))

        sql = source.client.iter_pages.call_args.args[0].render()
        self.assertIn("(tl.taxline = 'F')", sql)
        self.assertNotIn("tl.mainline = 'F'", sql)
        self.assertEqual(sync.soap_value({'kind': 'mainline', 'field': 'department'},
                                         records[0]['Department'])['name'], 'Dept 3')
        self.assertEqual([line['item']['id'] for line in records[0]['ItemList']], [7])
        # A transaction without a main-line row gets no department rather than failing.
        self.assertIsNone(records[1]['Department'])
        self.assertIsNone(sync.soap_value({'kind': 'mainline', 'field': 'department'},
                                          records[1]['Department']))

    def test_department_alone_still_fetches_lines_once_without_item_list(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.iter_pages.return_value = [[self.line_row(10, 'T', department=3)]]

        records = source._assemble_page([{'keycol': 10}], self.page_plan({}, {'Department': 'department'}))

        self.assertEqual(source.client.iter_pages.call_count, 1)
        self.assertIn("(tl.mainline = 'T')", source.client.iter_pages.call_args.args[0].render())
        self.assertEqual(records[0]['Department']['id'], 3)
        self.assertNotIn('ItemList', records[0])

    def test_purchase_order_expense_lines_split_from_item_lines(self):
        source = SuiteQLDataSource(NS_OBJECT_DEFINITIONS, account='123')
        source.client = mock.Mock()
        source.client.iter_pages.return_value = [[
            self.line_row(10, 'F', item=7), self.line_row(10, 'F', department=2)]]
        source._custom_columns = mock.Mock(return_value=[])
        plan = source._build_plan('PurchaseOrder', suiteql_datasource.SUITEQL_STREAM_METADATA['PurchaseOrder'],
                                  ['ItemList', 'ExpenseList'], None)

        record = source._assemble_page([{'keycol': 10}], plan)[0]

        self.assertEqual([line['item']['id'] for line in record['ItemList']], [7])
        self.assertEqual([line['department']['id'] for line in record['ExpenseList']], [2])
        fields = suiteql_datasource.SUITEQL_STREAM_METADATA['PurchaseOrder']['fields']
        expense = sync.soap_value(fields['ExpenseList'], record['ExpenseList'])
        self.assertEqual(list(expense), ['expense'])
        self.assertIsNone(sync.soap_value(fields['ExpenseList'], []))

    def test_streams_without_line_type_keep_every_line(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.iter_pages.return_value = [[
            self.line_row(10, 'F', item=7), self.line_row(10, 'F')]]

        record = source._assemble_page([{'keycol': 10}], self.page_plan({'ItemList': None}, {}))[0]

        self.assertEqual(len(record['ItemList']), 2)

    def test_no_line_query_when_neither_lines_nor_department_selected(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source._assemble_page([{'keycol': 10}], self.page_plan({}, {}))
        source.client.iter_pages.assert_not_called()

    def test_custom_columns_merged_across_rows(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.execute.return_value = [{'custentity_a': 1}, {'custentity_b': 2, 'id': 1}]
        self.assertEqual(source._custom_columns('customer', 'custentity', 'c', []),
                         ['custentity_a', 'custentity_b'])

    def test_custom_columns_use_stream_filter_and_sample_limit(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.execute.return_value = []
        source._custom_columns('transaction', 'custbody', 't', ["t.recordtype = 'invoice'"])
        source.client.execute.assert_called_once_with(
            "SELECT * FROM transaction t WHERE (t.recordtype = 'invoice')",
            limit=suiteql_datasource.CUSTOM_COLUMN_SAMPLE_SIZE
        )

    def test_custom_columns_add_metadata_fields_without_checking_them(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.execute.return_value = [{'custentity_a': 1}]
        source.client.record_field_names.return_value = ['companyName', 'custentity_a', 'custentity_EMPTY']

        self.assertEqual(source._custom_columns('customer', 'custentity', 'c', [], ['customer']),
                         ['custentity_a', 'custentity_empty'])
        source.client.record_field_names.assert_called_once_with('customer')
        # Only the sample query; metadata fields are not test-queried.
        source.client.execute.assert_called_once()

    def test_custom_columns_fall_back_to_sample_when_metadata_fails(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.execute.return_value = [{'custentity_a': 1}]
        source.client.record_field_names.side_effect = SymonException('forbidden', 'netSuite.NetSuiteQueryFailed')

        self.assertEqual(source._custom_columns('customer', 'custentity', 'c', [], ['customer']),
                         ['custentity_a'])

    def test_custom_columns_merge_metadata_across_record_types(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.execute.return_value = []
        fields = {'inventoryItem': ['custitem_color'], 'serviceSaleItem': ['custitem_hours']}

        def record_field_names(record_type):
            if record_type not in fields:
                raise SymonException('not found', 'netSuite.NetSuiteQueryFailed')
            return fields[record_type]

        source.client.record_field_names.side_effect = record_field_names

        self.assertEqual(
            source._custom_columns('item', 'custitem', 'i', [],
                                   ['inventoryItem', 'kitItem', 'serviceSaleItem']),
            ['custitem_color', 'custitem_hours']
        )

    def test_record_field_names_reads_schema_properties(self):
        session = mock.Mock()
        session.get.return_value = response(200, {'properties': {'id': {}, 'custbody_x': {}}})
        client = SuiteQLClient('123_SB1', FakeTokenManager(), session=session)

        self.assertEqual(client.record_field_names('salesOrder'), ['id', 'custbody_x'])
        url = session.get.call_args.args[0]
        self.assertEqual(url, 'https://123-sb1.suitetalk.api.netsuite.com'
                              '/services/rest/record/v1/metadata-catalog/salesOrder')
        self.assertEqual(session.get.call_args.kwargs['headers']['Accept'], 'application/schema+json')


class TestCurrenciesSuiteQL(unittest.TestCase):
    def setUp(self):
        self.source = SuiteQLDataSource(NS_OBJECT_DEFINITIONS, account='123')
        self.source.client = mock.Mock()
        self.source.client.iter_pages.side_effect = lambda query: iter([[]])
        self.catalog_entry = {
            'stream': 'Currencies',
            'schema': {'properties': {
                field['displayName']: {} for field in NS_OBJECT_DEFINITIONS['Currencies']
            }}
        }

    def test_every_selected_column_queried_without_a_test_query(self):
        list(self.source.query_stream(self.catalog_entry, None))

        self.assertIn('cur.symbol',
                      self.source.client.iter_pages.call_args.args[0].render().lower())
        self.source.client.execute.assert_not_called()

    def test_query_error_raised_to_the_user(self):
        self.source.client.iter_pages.side_effect = SymonException(
            'denied', 'netSuite.NetSuiteInsufficientPermissions')

        with self.assertRaises(SymonException):
            list(self.source.query_stream(self.catalog_entry, None))


class TestQueryErrors(unittest.TestCase):
    SQL = ("SELECT t.id AS keycol FROM transaction t "
           "LEFT JOIN transactionline ml ON ml.transaction = t.id AND ml.mainline = 'T' ORDER BY t.id ASC")

    def query_error(self, status, detail):
        return SuiteQLClient._query_error(
            response(status, {'o:errorDetails': [{'detail': detail}]}), self.SQL)

    def test_permission_error_names_tables_and_detail(self):
        error = self.query_error(403, 'Permission denied')
        self.assertEqual(error.code, 'netSuite.NetSuiteInsufficientPermissions')
        self.assertIn('transaction, transactionline', str(error))
        self.assertIn('Permission denied', str(error))

    def test_invalid_query_error_is_generic_and_details_only_logged(self):
        with self.assertLogs(level='ERROR') as logs:
            error = self.query_error(400, "Field 'class' for record 'transactionLine' was not found.")
        self.assertEqual(error.code, 'netSuite.NetSuiteInvalidQuery')
        self.assertIn('contact support', str(error))
        self.assertNotIn('transaction', str(error))
        self.assertNotIn("Field 'class'", str(error))
        self.assertIn("Field 'class'", logs.output[0])
        self.assertIn(self.SQL, logs.output[0])

    def test_internal_error_is_generic_and_details_only_logged(self):
        sql = "SELECT t.id AS keycol FROM transaction t WHERE (t.recordtype = 'invoice') ORDER BY t.id ASC"
        with self.assertLogs(level='ERROR') as logs:
            error = SuiteQLClient._query_error(response(500, {'o:errorDetails': [{
                'detail': 'An unexpected error occurred. Error ID: mx4uqnej1hufp6tltlxg6',
                'o:errorCode': 'UNEXPECTED_ERROR'}]}), sql)
        self.assertEqual(error.code, 'netSuite.NetSuiteQueryFailed')
        self.assertNotIn('invoice', str(error))
        self.assertNotIn('mx4uqnej1hufp6tltlxg6', str(error))
        self.assertIn('Error ID: mx4uqnej1hufp6tltlxg6', logs.output[0])
        self.assertIn('UNEXPECTED_ERROR', logs.output[0])
        self.assertIn(sql, logs.output[0])

    def test_error_without_a_body_is_generic(self):
        resp = response(502)
        resp.json.side_effect = ValueError('not json')
        with self.assertLogs(level='ERROR'):
            error = SuiteQLClient._query_error(resp, self.SQL)
        self.assertEqual(error.code, 'netSuite.NetSuiteQueryFailed')
        self.assertIn('contact support', str(error))

    def test_unexpected_status_names_tables(self):
        error = self.query_error(404, 'Not found')
        self.assertEqual(error.code, 'netSuite.NetSuiteQueryFailed')
        self.assertIn('unexpected error (404) while reading from: transaction, transactionline', str(error))


class TestCustomerPaymentsSuiteQL(unittest.TestCase):
    def setUp(self):
        self.source = SuiteQLDataSource(NS_OBJECT_DEFINITIONS, account='123')
        self.source._custom_columns = mock.Mock(return_value=[])
        display_names = ['Status', 'Cleared', 'Account', 'CustomerRef', 'Balance']
        self.plan = self.source._build_plan(
            'CustomerPayments', suiteql_datasource.SUITEQL_STREAM_METADATA['CustomerPayments'],
            display_names, None
        )
        self.aliases = {display_name: f'c{i}' for i, display_name in enumerate(display_names)}

    def test_query_uses_display_text_and_skips_balance(self):
        sql = self.plan['query'].render()
        self.assertIn('BUILTIN.DF(t.status) AS c0', sql)
        self.assertIn('BUILTIN.DF(t.account) AS n2', sql)
        self.assertIn('BUILTIN.DF(t.entity) AS n3', sql)
        self.assertNotIn('balance', sql.lower())
        self.assertNotIn('LEFT JOIN customer', sql)
        self.assertIn('Balance', self.plan['unsupported'])

    def test_values_converted_to_soap_format_in_sync(self):
        row = {'c0': 'Customer Payment : Deposited', 'c1': 'T', 'c2': 9, 'n2': '1000 Checking',
               'keycol': 1}
        record = self.source._assemble_page([row], self.plan)[0]
        fields = suiteql_datasource.SUITEQL_STREAM_METADATA['CustomerPayments']['fields']

        def soap(name):
            return sync.soap_value(fields[name], record[name])

        self.assertEqual(soap('Status'), 'Deposited')
        self.assertEqual(soap('Cleared'), 'True')
        self.assertEqual(soap('Account')['internalId'], '9')
        self.assertEqual(soap('Account')['name'], '1000 Checking')
        self.assertIsNone(soap('CustomerRef'))
        self.assertNotIn('Balance', record)


class TestNoJoins(unittest.TestCase):
    def setUp(self):
        self.source = SuiteQLDataSource(NS_OBJECT_DEFINITIONS, account='123')

    def plan(self, stream, display_names):
        return self.source._build_plan(
            stream, suiteql_datasource.SUITEQL_STREAM_METADATA[stream], display_names, None)

    def test_department_and_class_come_from_the_line_query_not_a_join(self):
        plan = self.plan('Invoice', ['Department', 'Class', 'TranId'])
        sql = plan['query'].render()
        self.assertNotIn('JOIN', sql)
        self.assertNotIn('department', sql)
        self.assertEqual(plan['mainline'], {'Department': 'department', 'Class': 'class'})
        self.assertEqual(plan['unsupported'], [])
        self.assertIn('t.tranid AS c2', sql)

    def test_inventory_item_currency_read_from_the_item_table(self):
        plan = self.plan('InventoryItem', ['Currency', 'ItemId'])
        sql = plan['query'].render()
        self.assertNotIn('JOIN', sql)
        self.assertIn('i.currency AS c0, BUILTIN.DF(i.currency) AS n0', sql)
        self.assertEqual(plan['unsupported'], [])

    def test_inventory_adjustment_location_read_from_the_transaction_table(self):
        plan = self.plan('InventoryAdjustment', ['AdjLocationRef', 'DepartmentRef'])
        sql = plan['query'].render()
        self.assertNotIn('JOIN', sql)
        self.assertIn('t.location AS c0, BUILTIN.DF(t.location) AS n0', sql)
        self.assertEqual(plan['mainline'], {'DepartmentRef': 'department'})

    def test_address_lists_read_from_the_transaction_addresses(self):
        for stream, names in (('SalesOrders', ['BillAddressList', 'ShipAddressList']),
                              ('PurchaseOrder', ['BillAddressList', 'ShipAddressList']),
                              ('CreditMemos', ['BillAddressList'])):
            with self.subTest(stream=stream):
                plan = self.plan(stream, names)
                sql = plan['query'].render()
                self.assertNotIn('JOIN', sql)
                self.assertIn('t.billingaddress AS c0, BUILTIN.DF(t.billingaddress) AS n0', sql)
                if 'ShipAddressList' in names:
                    self.assertIn('t.shippingaddress AS c1, BUILTIN.DF(t.shippingaddress) AS n1', sql)
                self.assertEqual(plan['unsupported'], [])

    def test_subsidiary_and_partner_read_from_the_same_table(self):
        for stream, name, sql_part in (
                ('InventoryItem', 'SubsidiaryList', 'BUILTIN.DF(i.subsidiary)'),
                ('Items', 'SubsidiaryList', 'BUILTIN.DF(i.subsidiary)'),
                ('Classifications', 'subsidiaryList', '.subsidiary)'),
                ('SalesOrders', 'PartnersList', 'BUILTIN.DF(t.partner)'),
                ('CreditMemos', 'PartnersList', 'BUILTIN.DF(t.partner)')):
            with self.subTest(stream=stream):
                plan = self.plan(stream, [name])
                sql = plan['query'].render()
                self.assertNotIn('JOIN', sql)
                self.assertIn(sql_part, sql)
                self.assertEqual(plan['unsupported'], [])

    def test_address_converted_to_a_soap_record_ref(self):
        expression = suiteql_datasource.SUITEQL_STREAM_METADATA['SalesOrders']['fields']['BillAddressList']
        self.assertEqual(sync.soap_value(expression, {'id': 12, 'name': 'Acme\n1 Main St'}),
                         {'name': 'Acme\n1 Main St', 'internalId': '12', 'externalId': None, 'type': None})
        self.assertIsNone(sync.soap_value(expression, {'id': None, 'name': None}))

    def test_columns_netsuite_does_not_expose_are_unsupported(self):
        self.assertEqual(self.plan('PriceLevel', ['UpdateExistingPrices'])['unsupported'],
                         ['UpdateExistingPrices'])
        self.assertEqual(self.plan('Currencies', ['InclInFxRateUpdates'])['unsupported'],
                         ['InclInFxRateUpdates'])

    def test_no_stream_queries_another_table(self):
        for stream, metadata in suiteql_datasource.SUITEQL_STREAM_METADATA.items():
            with self.subTest(stream=stream):
                self.source._custom_columns = mock.Mock(return_value=[])
                names = [name for name, field in metadata['fields'].items()
                         if field['kind'] != 'transactionLines']
                sql = self.plan(stream, names)['query'].render()
                self.assertNotIn('JOIN', sql)


class TestDatetimeColumns(unittest.TestCase):
    def setUp(self):
        self.source = SuiteQLDataSource(
            {'Customer': [{'displayName': 'lastModifiedDate', 'type': 'datetime'}]},
            account='123'
        )
        self.metadata = {'alias': 'c', 'table': 'customer', 'keyColumn': 'id',
                         'fields': {'lastModifiedDate': {'kind': 'column', 'expr': 'lastmodifieddate'}}}

    def test_selected_as_fixed_format(self):
        plan = self.source._build_plan(
            'Customer', self.metadata, ['lastModifiedDate'], None
        )
        self.assertEqual(plan['query'].select['c0'],
                         "TO_CHAR(c.lastmodifieddate, 'YYYY-MM-DD\"T\"HH24:MI:SSTZH:TZM')")

    def transform(self, value):
        plan = self.source._build_plan(
            'Customer', self.metadata, ['lastModifiedDate'], None
        )
        record = self.source._assemble_page([{'c0': value, 'keycol': 1}], plan)[0]
        ns = mock.Mock(ns_auth_method=AUTH_METHOD_OAUTH2)
        ns.data_source.stream_metadata.return_value = self.metadata
        schema = {'type': 'object', 'properties': {
            'lastModifiedDate': {'anyOf': [{'type': 'string', 'format': 'date-time'}, {'type': 'null'}]}
        }}

        with Transformer(pre_hook=sync.transform_data_hook(ns, 'Customer')) as transformer:
            return transformer.transform(record, schema)['lastModifiedDate']

    def test_account_local_time_converted_to_utc_like_soap(self):
        self.assertEqual(self.transform('2025-06-27T12:45:46-07:00'), '2025-06-27T19:45:46.000000Z')
        self.assertEqual(self.transform('2024-03-05T14:07:09-08:00'), '2024-03-05T22:07:09.000000Z')
        self.assertEqual(self.transform('2024-03-05T14:07:09+05:30'), '2024-03-05T08:37:09.000000Z')

    def test_utc_offset_unchanged(self):
        self.assertEqual(self.transform('2024-03-05T14:07:09+00:00'), '2024-03-05T14:07:09.000000Z')

    def test_null_datetime_stays_null(self):
        self.assertIsNone(self.transform(None))

    def test_boolean_t_f_converted_before_transformer(self):
        metadata = {'fields': {'IsInactive': {'kind': 'column', 'expr': 'isinactive'}}}
        ns = mock.Mock(ns_auth_method=AUTH_METHOD_OAUTH2)
        ns.data_source.stream_metadata.return_value = metadata
        schema = {'type': 'object', 'properties': {'IsInactive': {'type': ['boolean', 'null']}}}

        with Transformer(pre_hook=sync.transform_data_hook(ns, 'Customer')) as transformer:
            self.assertIs(transformer.transform({'IsInactive': 'F'}, schema)['IsInactive'], False)


if __name__ == '__main__':
    unittest.main()
