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
            "c.lastmodifieddate >= TO_DATE('2024-01-01 00:00:00', 'YYYY-MM-DD HH24:MI:SS')"
        )

    def test_negative_offset_converted_to_utc(self):
        self.assertIn("'2024-01-01 05:00:00'",
                      incremental_predicate('d', '2024-01-01T00:00:00-05:00'))

    def test_positive_offset_and_fraction(self):
        self.assertIn("'2023-12-31 22:00:00'",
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
                'readers': {}, 'lines': {'ItemList': 'item'}}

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

        self.assertEqual(source._custom_columns('customer', 'custentity', 'c', [], 'customer'),
                         ['custentity_a', 'custentity_empty'])
        source.client.record_field_names.assert_called_once_with('customer')
        # Only the sample query; metadata fields are not test-queried.
        source.client.execute.assert_called_once()

    def test_custom_columns_fall_back_to_sample_when_metadata_fails(self):
        source = SuiteQLDataSource({}, account='123')
        source.client = mock.Mock()
        source.client.execute.return_value = [{'custentity_a': 1}]
        source.client.record_field_names.side_effect = SymonException('forbidden', 'netSuite.NetSuiteQueryFailed')

        self.assertEqual(source._custom_columns('customer', 'custentity', 'c', [], 'customer'),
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

        self.assertIn('inclinfxrateupdates',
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

    def test_bad_field_error_names_tables_and_detail(self):
        error = self.query_error(400, "Field 'class' for record 'transactionLine' was not found.")
        self.assertEqual(error.code, 'netSuite.NetSuiteInvalidQuery')
        self.assertIn('transaction, transactionline', str(error))
        self.assertIn("Field 'class'", str(error))
        self.assertNotIn('contact support', str(error))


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


class TestMainlineRefs(unittest.TestCase):
    def test_department_and_class_share_one_mainline_join(self):
        source = SuiteQLDataSource(NS_OBJECT_DEFINITIONS, account='123')
        plan = source._build_plan(
            'Invoice', suiteql_datasource.SUITEQL_STREAM_METADATA['Invoice'],
            ['Department', 'Class'], None
        )
        sql = plan['query'].render()
        self.assertIn('BUILTIN.DF(ml.department) AS n0', sql)
        self.assertIn('BUILTIN.DF(ml.class) AS n1', sql)
        self.assertEqual(sql.count('LEFT JOIN transactionline ml'), 1)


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
                         "TO_CHAR(c.lastmodifieddate, 'YYYY-MM-DD HH24:MI:SS')")

    def test_transformer_formats_like_soap(self):
        plan = self.source._build_plan(
            'Customer', self.metadata, ['lastModifiedDate'], None
        )
        record = self.source._assemble_page([{'c0': '2024-03-05 14:07:09', 'keycol': 1}], plan)[0]
        ns = mock.Mock(ns_auth_method=AUTH_METHOD_OAUTH2)
        ns.data_source.stream_metadata.return_value = self.metadata
        schema = {'type': 'object', 'properties': {
            'lastModifiedDate': {'anyOf': [{'type': 'string', 'format': 'date-time'}, {'type': 'null'}]}
        }}

        with Transformer(pre_hook=sync.transform_data_hook(ns, 'Customer')) as transformer:
            output = transformer.transform(record, schema)

        self.assertEqual(output['lastModifiedDate'], '2024-03-05T14:07:09.000000Z')

    def test_boolean_t_f_converted_before_transformer(self):
        metadata = {'fields': {'IsInactive': {'kind': 'column', 'expr': 'isinactive'}}}
        ns = mock.Mock(ns_auth_method=AUTH_METHOD_OAUTH2)
        ns.data_source.stream_metadata.return_value = metadata
        schema = {'type': 'object', 'properties': {'IsInactive': {'type': ['boolean', 'null']}}}

        with Transformer(pre_hook=sync.transform_data_hook(ns, 'Customer')) as transformer:
            self.assertIs(transformer.transform({'IsInactive': 'F'}, schema)['IsInactive'], False)


if __name__ == '__main__':
    unittest.main()
