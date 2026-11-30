import time
import dateutil.parser as parser
import datetime
import singer
import singer.utils as singer_utils
from singer import Transformer, metadata, metrics
from requests.exceptions import RequestException
from jsonpath_ng import jsonpath, parse
import json
from zeep.helpers import serialize_object
from tap_netsuite.netsuite import AUTH_METHOD_OAUTH2
from tap_netsuite.netsuite.exceptions import SymonException, TapNetSuiteException
from tap_netsuite.netsuite.suiteql_datasource import TRANSACTION_LINE_FIELDS
import types

LOGGER = singer.get_logger()

# OAuth/SuiteQL values are converted to SOAP's format below. Dates need nothing: the Singer
# Transformer already turns any date string into RFC 3339, the same as SOAP's datetimes.

# SuiteQL returns short codes for some columns; SOAP returns these values instead.
VALUE_MAPS = {
    'accountType': {
        'AcctPay': '_accountsPayable',
        'AcctRec': '_accountsReceivable',
        'Bank': '_bank',
        'COGS': '_costOfGoodsSold',
        'CredCard': '_creditCard',
        'DeferExpense': '_deferredExpense',
        'DeferRevenue': '_deferredRevenue',
        'Equity': '_equity',
        'Expense': '_expense',
        'FixedAsset': '_fixedAsset',
        'Income': '_income',
        'LongTermLiab': '_longTermLiability',
        'NonPosting': '_nonPosting',
        'OthAsset': '_otherAsset',
        'OthCurrAsset': '_otherCurrentAsset',
        'OthCurrLiab': '_otherCurrentLiability',
        'OthExpense': '_otherExpense',
        'OthIncome': '_otherIncome',
        'Stat': '_statistical',
        'UnbilledRec': '_unbilledReceivable',
    },
    # Booleans typed as string in the schema; SOAP's True/False ends up as 'True'/'False'.
    'booleanString': {'T': 'True', 'F': 'False'},
}


def suiteql_boolean(value):
    """SuiteQL booleans are 'T'/'F'; the Transformer would read 'F' as True."""
    if isinstance(value, str) and value.upper() in ('T', 'F'):
        return value.upper() == 'T'
    return value


def soap_ref(value):
    """{'id', 'name'} from SuiteQL -> SOAP's {'name', 'internalId', 'externalId', 'type'}."""
    if not value or (value.get('id') is None and value.get('name') is None):
        return None
    return {
        'name': value.get('name'),
        'internalId': None if value.get('id') is None else str(value['id']),
        'externalId': None,
        'type': None
    }


def soap_line(line, sign):
    """One transaction line, keyed by SOAP line field, converted to SOAP's values."""
    result = {}
    for soap_name, _, kind in TRANSACTION_LINE_FIELDS:
        value = line.get(soap_name)
        if kind == 'ref':
            value = soap_ref(value)
        elif kind == 'boolean':
            value = suiteql_boolean(value)
        elif kind == 'signed' and isinstance(value, (int, float)):
            # Sales transactions store line amounts negated; SOAP shows them positive.
            value = value * sign
        result[soap_name] = value
    return result


def soap_value(expression, value, is_boolean=False, line_sign=1):
    """Convert one SuiteQL field value to SOAP's format, based on its suiteql_streams.json mapping."""
    kind = expression['kind']
    if kind in ('ref', 'mainlineRef'):
        return soap_ref(value)
    if kind == 'customFields':
        if not value:
            return None
        return {'customField': [{'scriptId': column, 'value': v} for column, v in value.items()]}
    if kind == 'transactionLines':
        if not value:
            return None
        return {expression.get('wrapper', 'line'): [soap_line(line, line_sign) for line in value]}
    if is_boolean:
        return suiteql_boolean(value)
    if expression.get('stripPrefix') and isinstance(value, str) and ' : ' in value:
        # 'Customer Payment : Deposited' (BUILTIN.DF on status) -> 'Deposited'
        return value.rsplit(' : ', 1)[1]
    if 'valueMap' in expression:
        return VALUE_MAPS[expression['valueMap']].get(value, value)
    return value


def get_internal_name_by_name(ns, stream):
    to_return = {}
    object_definition = ns.describe(stream)
    for element in object_definition:
        to_return[element.get('displayName')] = element.get('name')

    return to_return


def transform_data_hook(ns, stream):
    # SuiteQL records are already keyed by display name; SOAP records use internal names.
    is_oauth = ns.ns_auth_method == AUTH_METHOD_OAUTH2
    if is_oauth:
        stream_metadata = ns.data_source.stream_metadata(stream)
        expressions = stream_metadata.get('fields', {})
        line_sign = stream_metadata.get('lineSign', 1)

    def pre_hook(data, typ, schema):
        if not is_oauth:
            internal_name_by_property = get_internal_name_by_name(ns, stream)
        result = data
        if isinstance(data, dict):
            result = {}
            schema_properties = schema.get('properties', {})
            for _property in schema_properties:
                prop = _property if is_oauth else internal_name_by_property[_property]
                data_property = data.get(prop, None)
                if is_oauth and _property in expressions:
                    is_boolean = 'boolean' in schema_properties[_property].get('type', [])
                    data_property = soap_value(expressions[_property], data_property, is_boolean, line_sign)
                if isinstance(data_property, datetime.datetime) is True:
                    data_property = data_property.isoformat()
                result[_property] = data_property

            if not typ == 'object':
                result = json.dumps(data, default=str)

        # NetSuite can return the value '0.0' for integer typed fields. This
        # causes a schema violation. Convert it to '0' if schema['type'] has
        # integer.
        if data == '0.0' and 'integer' in schema.get('type', []):
            result = '0'

        # NetSuite Bulk API returns CSV's with empty strings for text fields.
        # When the text field is nillable and the data value is an empty string,
        # change the data so that it is None.
        if data == "" and "null" in schema['type']:
            result = None

        return result

    return pre_hook


def get_stream_version(catalog_entry, state):
    tap_stream_id = catalog_entry['tap_stream_id']
    catalog_metadata = metadata.to_map(catalog_entry['metadata'])
    replication_key = catalog_metadata.get((), {}).get('replication-key')

    if singer.get_bookmark(state, tap_stream_id, 'version') is None:
        stream_version = int(time.time() * 1000)
    else:
        stream_version = singer.get_bookmark(state, tap_stream_id, 'version')

    if replication_key:
        return stream_version
    return int(time.time() * 1000)


def sync_stream(ns, catalog_entry, state):
    stream = catalog_entry['stream']

    with metrics.record_counter(stream) as counter:
        try:
            sync_records(ns, catalog_entry, state, counter)
            singer.write_state(state)
        except RequestException as ex:
            raise Exception("Error syncing {}: {} Response: {}".format(
                stream, ex, ex.response.text))
        except Exception as ex:
            # Keep OAuth error codes intact instead of wrapping them in a generic exception.
            if ns.ns_auth_method == AUTH_METHOD_OAUTH2 and isinstance(ex, (SymonException, TapNetSuiteException)):
                raise
            if 'Invalid login attempt' in str(ex):
                raise SymonException('The consumer key, consumer secret, token ID, or token secret provided is incorrect. Please check and try again.', 'netSuite.NetSuiteInvalidKey')
            raise Exception("Error syncing {}: {}".format(
                stream, ex)) from ex

        return counter


def sync_records(ns, catalog_entry, state, counter):
    chunked_bookmark = singer_utils.strptime_with_tz(ns.get_start_date(state, catalog_entry))
    stream = catalog_entry['stream']
    schema = catalog_entry['schema']
    stream_alias = catalog_entry.get('stream_alias')
    catalog_metadata = metadata.to_map(catalog_entry['metadata'])
    replication_key = catalog_metadata.get((), {}).get('replication-key')
    stream_version = get_stream_version(catalog_entry, state)
    activate_version_message = singer.ActivateVersionMessage(stream=(stream_alias or stream),
                                                             version=stream_version)

    start_time = singer_utils.now()

    LOGGER.info('Syncing NetSuite data for stream %s', stream)

    previous_max_replication_key = None

    is_oauth = ns.ns_auth_method == AUTH_METHOD_OAUTH2
    query_result = ns.query(catalog_entry, state)

    if not isinstance(query_result, types.GeneratorType):
        if query_result is not None:
            query_result = [query_result]
        else:
            query_result = []

    for page in query_result:
        for rec in page:
            counter.increment()
            with Transformer(pre_hook=transform_data_hook(ns, stream)) as transformer:
                if not is_oauth:
                    rec = serialize_object(rec)
                rec = transformer.transform(rec, schema)

            singer.write_message(
                singer.RecordMessage(
                    stream=(
                            stream_alias or stream),
                    record=rec,
                    version=stream_version,
                    time_extracted=start_time))

            if replication_key:
                _rec = rec.get(replication_key, None)
                original_replication_key_value = ""
                replication_key_value = None
                if replication_key and _rec is not None:
                    original_replication_key_value = _rec
                    replication_key_value = singer_utils.strptime_with_tz(original_replication_key_value)

                if previous_max_replication_key is None or (
                        replication_key_value and replication_key_value <= start_time and replication_key_value > previous_max_replication_key
                ):
                    state = singer.write_bookmark(
                        state,
                        catalog_entry['tap_stream_id'],
                        replication_key,
                        original_replication_key_value)
                    previous_max_replication_key = replication_key_value


    if not replication_key:
        singer.write_message(activate_version_message)
        state = singer.write_bookmark(
            state, catalog_entry['tap_stream_id'], 'version', None)
