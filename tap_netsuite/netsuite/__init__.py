#!/usr/bin/env python3
import os
import singer
from typing import Dict
import singer.utils as singer_utils
from singer import metadata
from tap_netsuite.netsuite.exceptions import SymonException
from tap_netsuite.netsuite.soap import Soap
from tap_netsuite.netsuite.oauth import (
    NetSuiteOAuthAuthorizationCodeTokenManager,
    apply_refreshed_oauth_tokens,
    resolve_account_id,
)
from tap_netsuite.netsuite.suiteql import SuiteQLClient
from tap_netsuite.netsuite.suiteql_datasource import SuiteQLDataSource

LOGGER = singer.get_logger()

# TBA uses SOAP; OAuth 2.0 uses REST/SuiteQL.
AUTH_METHOD_TBA = 'tba'
AUTH_METHOD_OAUTH2 = 'oauth2AuthorizationCode'


def _get_abs_path(path: str) -> str:
    return os.path.join(os.path.dirname(os.path.realpath(__file__)), path)


def _load_object_definitions() -> Dict:
    """Loads a JSON schema file for a given
    NetSuite Report resource into a dict representation.
    """
    schema_path = _get_abs_path("schemas")
    return singer.utils.load_json(f"{schema_path}/object_definition.json")


NS_OBJECT_DEFINITIONS = _load_object_definitions()
NS_OBJECTS = NS_OBJECT_DEFINITIONS.keys()


def field_to_property_schema(field, suiteql_oauth=False):  # pylint:disable=too-many-branches

    number_type = {
        "type": [
            "null",
            "number"
        ]
    }

    string_type = {
        "type": [
            "string",
            "null"
        ]
    }

    boolean_type = {
        "type": [
            "boolean",
            "null"
        ]
    }

    datetime_type = {
        "anyOf": [
            {
                "type": "string",
                "format": "date-time"
            },
            string_type
        ]
    }

    object_type = {
        "type": [
            "null",
            "object"
        ]
    }

    array_type = {
        "type": "array"
    }

    ns_types = {
        "number": number_type,
        "string": string_type,
        "datetime": datetime_type,
        "object": object_type,
        "array": array_type,
        "boolean": boolean_type,
        "object_reference": string_type,
        "email": string_type,
        "address": string_type,
        "metadata": string_type
    }

    ns_type = field['type']
    if suiteql_oauth and ns_type == 'boolean':
        return string_type
    return ns_types[ns_type]


class NetSuite:

    def __init__(self,
                 ns_account=None,
                 ns_consumer_key=None,
                 ns_consumer_secret=None,
                 ns_token_key=None,
                 ns_token_secret=None,
                 is_sandbox=True,
                 select_fields_by_default=None,
                 default_start_date=None,
                 ns_auth_method=None,
                 ns_client_id=None,
                 ns_access_token=None,
                 ns_refresh_token=None,
                 ns_client_secret=None,
                 oauth_config=None):

        self.ns_account = ns_account
        self.ns_consumer_key = ns_consumer_key
        self.ns_consumer_secret = ns_consumer_secret
        self.ns_token_key = ns_token_key
        self.ns_token_secret = ns_token_secret
        self.is_sandbox = is_sandbox

        self.ns_auth_method = ns_auth_method or AUTH_METHOD_TBA
        self.ns_client_id = ns_client_id
        self.ns_access_token = ns_access_token
        self.ns_refresh_token = ns_refresh_token
        self.ns_client_secret = ns_client_secret
        self.oauth_config = oauth_config
        self.select_fields_by_default = select_fields_by_default is True or (
                isinstance(select_fields_by_default, str) and select_fields_by_default.lower() == 'true')

        self.default_start_date = default_start_date

        self.data_source = None

        # validate start_date
        if default_start_date is not None:
            singer_utils.strptime(default_start_date)

    def describe(self, sobject=None):
        """Describes all objects or a specific object"""
        if sobject is None:
            return NS_OBJECTS
        else:
            return NS_OBJECT_DEFINITIONS[sobject]

    def connect(self, caching=True):
        """Connect using the configured authentication method."""
        if self.ns_auth_method == AUTH_METHOD_OAUTH2:
            def oauth_tokens_refreshed(access_token, refresh_token):
                self.ns_access_token = access_token
                self.ns_refresh_token = refresh_token
                apply_refreshed_oauth_tokens(self.oauth_config, access_token, refresh_token)

            token_manager = NetSuiteOAuthAuthorizationCodeTokenManager(
                account_id=resolve_account_id(self.ns_account, self.is_sandbox),
                client_id=self.ns_client_id,
                client_secret=self.ns_client_secret,
                refresh_token=self.ns_refresh_token,
                access_token=self.ns_access_token,
                on_tokens_refreshed=oauth_tokens_refreshed,
            )
            self.data_source = SuiteQLDataSource(
                NS_OBJECT_DEFINITIONS,
                SuiteQLClient(account_id=token_manager.account_id, token_manager=token_manager),
            )
        elif self.ns_auth_method == AUTH_METHOD_TBA:
            self.data_source = Soap(
                account=self.ns_account,
                consumer_key=self.ns_consumer_key,
                consumer_secret=self.ns_consumer_secret,
                token_key=self.ns_token_key,
                token_secret=self.ns_token_secret,
                is_sandbox=self.is_sandbox,
                caching=caching
            )
            self.data_source.connect()
        else:
            raise SymonException(
                f'Unknown NetSuite authentication method: {self.ns_auth_method}.',
                'netSuite.NetSuiteUnknownAuthMethod'
            )

    def get_start_date(self, state, catalog_entry):
        catalog_metadata = metadata.to_map(catalog_entry['metadata'])
        replication_key = catalog_metadata.get((), {}).get('replication-key')

        return (singer.get_bookmark(state,
                                    catalog_entry['tap_stream_id'],
                                    replication_key) or self.default_start_date)

    def query(self, catalog_entry, state):
        start_date = self.get_start_date(state, catalog_entry)
        return self.data_source.query_stream(catalog_entry, start_date)
