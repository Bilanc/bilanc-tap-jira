from datetime import datetime, timedelta
import time
import threading
import re
from requests.exceptions import HTTPError, ChunkedEncodingError
from requests.auth import HTTPBasicAuth
from urllib3.exceptions import IncompleteRead, ProtocolError
import requests
from singer import metrics
import singer
import backoff
import json
from tap_jira.nango import (
    NANGO_EXPIRY_MARGIN,
    fetch_nango_connection,
    parse_expires_at,
    seconds_until_refresh,
    uses_nango,
)

# Jira OAuth tokens last for 3600 seconds. We set it to 3500 to try to
# come in under the limit.
REFRESH_TOKEN_EXPIRATION_PERIOD = 3500
REFRESH_RETRY_PERIOD = 60

# The project plan for this tap specified:
# > our past experience has shown that issuing queries no more than once every
# > 10ms can help avoid performance issues
TIME_BETWEEN_REQUESTS = timedelta(microseconds=10e3)
REQUEST_TIMEOUT = 300

LOGGER = singer.get_logger()

# Paths for which a 404 is treated as transient and retried
RETRYABLE_NOT_FOUND_PATHS = ("/rest/api/2/search/jql", "/rest/api/3/search/jql")

class JiraError(Exception):
    def __init__(self, message=None, response=None):
        super().__init__(message)
        self.message = message
        self.response = response

class JiraBackoffError(JiraError):
    pass

class JiraBadRequestError(JiraError):
    pass

class JiraUnauthorizedError(JiraError):
    pass

class JiraForbiddenError(JiraError):
    pass

class JiraSubRequestFailedError(JiraError):
    pass

class JiraBadGatewayError(JiraBackoffError):
    pass

class JiraConflictError(JiraError):
    pass

class JiraNotFoundError(JiraError):
    pass

class JiraTransientNotFoundError(JiraNotFoundError):
    """404 from the issues search endpoint; Jira intermittently returns
    "Issue does not exist or you do not have permission to see it" for a
    JQL search when an issue in the result set disappears mid-request,
    and the same request succeeds when repeated."""

class JiraRateLimitError(JiraBackoffError):
    pass

class JiraServiceUnavailableError(JiraBackoffError):
    pass

class JiraGatewayTimeoutError(JiraBackoffError):
    pass

class JiraInternalServerError(JiraBackoffError):
    pass

class JiraNotImplementedError(JiraError):
    pass

def should_retry_httperror(exception):
    """ Retry 500-range errors, ConnectionErrors, and broken/incomplete responses. """
    # ConnectionError, ChunkedEncodingError, ProtocolError and IncompleteRead
    # are thrown without a response (requests wraps urllib3's ProtocolError /
    # IncompleteRead into ChunkedEncodingError while reading the body)
    if getattr(exception, "response", None) is None or isinstance(exception, (ProtocolError, IncompleteRead)):
        return True

    return 500 <= exception.response.status_code < 600

def should_retry_oauth_httperror(exception):
    """ Retry 5xx and 429 from the Atlassian OAuth endpoints, and ConnectionErrors. """
    if exception.response is None:
        return True
    return exception.response.status_code == 429 or should_retry_httperror(exception)

ERROR_CODE_EXCEPTION_MAPPING = {
    400: {
        "raise_exception": JiraBadRequestError,
        "message": "A validation exception has occurred."
    },
    401: {
        "raise_exception": JiraUnauthorizedError,
        "message": "Invalid authorization credentials."
    },
    403: {
        "raise_exception": JiraForbiddenError,
        "message": "User does not have permission to access the resource."
    },
    404: {
        "raise_exception": JiraNotFoundError,
        "message": "The resource you have specified cannot be found."
    },
    409: {
        "raise_exception": JiraConflictError,
        "message": "The request does not match our state in some way."
    },
    429: {
        "raise_exception": JiraRateLimitError,
        "message": "The API rate limit for your organisation/application pairing has been exceeded."
    },
    449:{
        "raise_exception": JiraSubRequestFailedError,
        "message": "The API was unable to process every part of the request."
    },
    500: {
        "raise_exception": JiraInternalServerError,
        "message": "The server encountered an unexpected condition which prevented" \
            " it from fulfilling the request."
    },
    501: {
        "raise_exception": JiraNotImplementedError,
        "message": "The server does not support the functionality required to fulfill the request."
    },
    502: {
        "raise_exception": JiraBadGatewayError,
        "message": "Server received an invalid response."
    },
    503: {
        "raise_exception": JiraServiceUnavailableError,
        "message": "API service is currently unavailable."
    },
    504: {
        "raise_exception": JiraGatewayTimeoutError,
        "message": "API service time out, please check Jira server."
    }
}

def check_status(response):
    # Forming a response message for raising custom exception
    try:
        response_json = response.json()
    except Exception: # pylint: disable=broad-except
        response_json = {}
    if response.status_code != 200:
        message = "HTTP-error-code: {}, Error: {}".format(
            response.status_code,
            response_json.get("errorMessages", [ERROR_CODE_EXCEPTION_MAPPING.get(
                response.status_code, {}).get("message", "Unknown Error")])[0]
        )
        exc = ERROR_CODE_EXCEPTION_MAPPING.get(
            response.status_code, {}).get("raise_exception", JiraError)
        raise exc(message, response) from None

def is_retryable_not_found(path):
    return path in RETRYABLE_NOT_FOUND_PATHS

class Client():
    def __init__(self, config, config_path):
        self.config = config
        self.uses_nango = uses_nango(config)
        self.is_cloud = self.uses_nango or 'client_id' in config.keys()
        self.session = requests.Session()
        self.next_request_at = datetime.now()
        self.user_agent = config.get("user_agent")
        self.request_timeout = float(config.get("request_timeout") or REQUEST_TIMEOUT)
        self.login_timer = None

        if self.uses_nango:
            LOGGER.info("Using Nango OAuth credentials")
            self.auth = None
            self.base_url = 'https://api.atlassian.com/ex/jira/{}{}'
            self.site_name = config.get('site_name')
            self.access_token = None
            self.nango_connection_config = {}
            self.refresh_credentials()
            self.cloud_id = self._get_cloud_id(
                config.get('cloud_id') or self.nango_connection_config.get('cloudId')
            )
            self.test_credentials_are_authorized()
        elif self.is_cloud:
            LOGGER.info("Using OAuth based API authentication")
            self.auth = None
            self.base_url = 'https://api.atlassian.com/ex/jira/{}{}'
            self.config_path = config_path
            self.access_token = config.get('access_token')
            self.refresh_token = config.get('refresh_token')
            self.oauth_client_id = config.get('client_id')
            self.oauth_client_secret = config.get('client_secret')
            self.site_name = config.get('site_name')
            self.refresh_credentials()
            self.cloud_id = self._get_cloud_id()

            # Only appears to be needed once for any 6 hour period. If
            # running the tap for more than 6 hours is needed this will
            # likely need to be more complicated.
            self.test_credentials_are_authorized()
        else:
            LOGGER.info("Using Basic Auth API authentication")
            self.base_url = config.get("base_url")
            self.auth = HTTPBasicAuth(config.get("username"), config.get("password"))
            self.test_basic_credentials_are_authorized()

    def url(self, path):
        if self.is_cloud:
            return self.base_url.format(self.cloud_id, path)

        # defend against if the base_url does or does not provide https://
        base_url = self.base_url
        base_url = re.sub('^http[s]?://', '', base_url)
        base_url = 'https://' + base_url
        return base_url.rstrip("/") + "/" + path.lstrip("/")

    def _headers(self, headers):
        headers = headers.copy()
        if self.user_agent:
            headers["User-Agent"] = self.user_agent

        if self.is_cloud:
            # Add OAuth Headers
            headers['Accept'] = 'application/json'
            headers['Authorization'] = 'Bearer {}'.format(self.access_token)

        return headers

    @backoff.on_exception(backoff.expo,
                          (requests.exceptions.ConnectionError, requests.exceptions.Timeout, HTTPError,
                           ChunkedEncodingError, ProtocolError, IncompleteRead),
                          jitter=None,
                          max_tries=6,
                          giveup=lambda e: not should_retry_httperror(e))
    def send(self, method, path, headers={}, **kwargs):
        if self.is_cloud:
            # OAuth Path
            request = requests.Request(method,
                                       self.url(path),
                                       headers=self._headers(headers),
                                       **kwargs)
        else:
            # Basic Auth Path
            request = requests.Request(method,
                                       self.url(path),
                                       auth=self.auth,
                                       headers=self._headers(headers),
                                       **kwargs)
        return self.session.send(request.prepare(), timeout=self.request_timeout)

    @backoff.on_exception(backoff.constant,
                          JiraTransientNotFoundError,
                          max_tries=4,
                          interval=30)
    @backoff.on_exception(backoff.constant,
                          JiraBackoffError,
                          max_tries=10,
                          interval=60)
    def request(self, tap_stream_id, *args, **kwargs):
        wait = (self.next_request_at - datetime.now()).total_seconds()
        if wait > 0:
            time.sleep(wait)
        with metrics.http_request_timer(tap_stream_id) as timer:
            response = self.send(*args, **kwargs)
            self.next_request_at = datetime.now() + TIME_BETWEEN_REQUESTS
            timer.tags[metrics.Tag.http_status_code] = response.status_code
        try:
            check_status(response)
        except JiraNotFoundError as exc:
            path = args[1] if len(args) > 1 else kwargs.get("path", "")
            if is_retryable_not_found(path):
                LOGGER.warning("Transient 404 from %s, retrying: %s", path, exc.message)
                raise JiraTransientNotFoundError(exc.message, exc.response) from None
            raise
        return response.json()
    
    @backoff.on_exception(backoff.expo,
                          (requests.exceptions.ConnectionError, HTTPError),
                          jitter=None,
                          max_tries=6,
                          giveup=lambda e: not should_retry_oauth_httperror(e))
    def _get_cloud_id(self, cloud_id=None):
        url = "https://api.atlassian.com/oauth/token/accessible-resources"
        headers = {
            'Authorization': f'Bearer {self.access_token}',
            'Accept': 'application/json'
            }
        response = requests.request("GET", url, headers=headers)
        response.raise_for_status()
        resources = response.json()
        if cloud_id:
            resource = next((d for d in resources if d["id"] == cloud_id), None)
        elif self.site_name:
            resource = next((d for d in resources if d["name"] == self.site_name), None)
        elif len(resources) == 1:
            resource = resources[0]
        else:
            resource = None
        cloud_id = resource["id"] if resource else None
        if resource:
            self.site_name = resource["name"]
            self.config["site_name"] = resource["name"]
        if not cloud_id:
            raise JiraForbiddenError(f"Invalid or not authorized site_name ({self.site_name}): {response.text}")
        return cloud_id

    @backoff.on_exception(backoff.expo,
                          (requests.exceptions.ConnectionError, HTTPError),
                          jitter=None,
                          max_tries=6,
                          giveup=lambda e: not should_retry_oauth_httperror(e))
    def _post_refresh_token(self, body):
        resp = self.session.post("https://auth.atlassian.com/oauth/token", data=body)
        LOGGER.info(f"REFRESH RESPONSE: {resp.text}")
        resp.raise_for_status()
        return resp

    def refresh_credentials(self):
        if self.uses_nango:
            scheduled = self.login_timer is not None
            try:
                self.refresh_nango_credentials()
            except Exception:
                if scheduled:
                    LOGGER.warning("Scheduled Nango token refresh failed, retrying in %s seconds", REFRESH_RETRY_PERIOD)
                    self._schedule_refresh(REFRESH_RETRY_PERIOD)
                raise
            return
        LOGGER.info(f"Refresh Credentials.")
        body = {"grant_type": "refresh_token",
                "client_id": self.oauth_client_id,
                "client_secret": self.oauth_client_secret,
                "refresh_token": self.refresh_token}
        resp = None
        scheduled = self.login_timer is not None
        try:
            with open(self.config_path, 'r') as f:
                creds = json.load(f)
            resp = self._post_refresh_token(body)
            resp_json = resp.json()
            self.access_token = resp_json['access_token']
            self.refresh_token = resp_json['refresh_token']
            creds.update(resp_json)
            with open(self.config_path, 'w') as f:
                json.dump(creds, f, indent=4)
        except Exception as ex:
            error_message = str(ex)
            resp = resp if resp is not None else getattr(ex, 'response', None)
            if resp is not None:
                error_message = error_message + ", Response from Jira: {}".format(resp.text)
            if scheduled:
                LOGGER.warning("Scheduled token refresh failed, retrying in %s seconds", REFRESH_RETRY_PERIOD)
                self._schedule_refresh(REFRESH_RETRY_PERIOD)
            raise Exception(error_message) from ex
        self._schedule_refresh(REFRESH_TOKEN_EXPIRATION_PERIOD)

    def _schedule_refresh(self, delay):
        LOGGER.info("Starting new login timer")
        self.login_timer = threading.Timer(delay, self.refresh_credentials)
        self.login_timer.start()

    def refresh_nango_credentials(self):
        connection = fetch_nango_connection(self.config)
        credentials = connection.get("credentials") or {}
        expiry = parse_expires_at(credentials.get("expires_at"))
        if expiry and expiry - NANGO_EXPIRY_MARGIN <= datetime.now(expiry.tzinfo):
            connection = fetch_nango_connection(self.config, force_refresh=True)
            credentials = connection.get("credentials") or {}
            expiry = parse_expires_at(credentials.get("expires_at"))
            if expiry and expiry <= datetime.now(expiry.tzinfo):
                raise JiraUnauthorizedError(
                    "Nango returned an expired access token after force_refresh "
                    f"(expires_at={credentials.get('expires_at')}); the connection may have "
                    "no refresh token (offline_access scope) and need reconnecting"
                )
        self.access_token = credentials.get("access_token")
        if not self.access_token:
            raise JiraUnauthorizedError("Nango connection has no access token")
        self.nango_connection_config = connection.get("connection_config") or {}
        refresh_in = seconds_until_refresh(
            credentials.get("expires_at"), REFRESH_TOKEN_EXPIRATION_PERIOD
        )
        LOGGER.info(f"Fetched Nango access token; refreshing again in {int(refresh_in)}s")
        self.login_timer = threading.Timer(refresh_in, self.refresh_credentials)
        self.login_timer.daemon = True
        self.login_timer.start()

    def test_credentials_are_authorized(self):
        # Assume that everyone has issues, so we try and hit that endpoint
        self.request("issues", "GET", "/rest/api/3/search/jql",
                     params={"jql": "updated >= -1d", "maxResults": 1})

    def test_basic_credentials_are_authorized(self):
        # Make a call to myself endpoint for verify creds
        self.request("test", "GET", "/rest/api/2/myself")


class Paginator():
    def __init__(self, client, page_num=0, order_by=None, items_key="values"):
        self.client = client
        self.next_page_num = page_num
        self.order_by = order_by
        self.items_key = items_key

    def pages(self, *args, **kwargs):
        """Returns a generator which yields pages of data. When a given page is
        yielded, the next_page_num property can be used to know what the index
        of the next page is (useful for bookmarking).

        :param args: Passed to Client.request
        :param kwargs: Passed to Client.request
        """
        params = kwargs.pop("params", {}).copy()
        while self.next_page_num is not None:
            params["startAt"] = self.next_page_num
            if self.order_by:
                params["orderBy"] = self.order_by
            response = self.client.request(*args, params=params, **kwargs)
            if self.items_key:
                page = response[self.items_key]
            else:
                page = response

            # Accounts for responses that don't nest their results in a
            # key by falling back to the params `maxResults` setting.
            if 'maxResults' in response:
                max_results = response['maxResults']
            else:
                max_results = params['maxResults']

            if len(page) < max_results:
                self.next_page_num = None
            else:
                self.next_page_num += max_results

            if page:
                yield page

class IssuesPaginator(Paginator):

    def pages(self, *args, **kwargs):
        """Returns a generator which yields pages of data. When a given page is
        yielded, the next_page_num property can be used to know what the index
        of the next page is (useful for bookmarking).

        :param args: Passed to Client.request
        :param kwargs: Passed to Client.request
        """
        params = kwargs.pop("params", {}).copy()
        has_more_pages = True

        while has_more_pages:
            if self.next_page_num:
                if isinstance(self.next_page_num, str):
                    params["nextPageToken"] = self.next_page_num
            if self.order_by:
                params["orderBy"] = self.order_by
            response = self.client.request(*args, params=params, **kwargs)
            if self.items_key:
                page = response[self.items_key]
            else:
                page = response

            # Accounts for responses that don't nest their results in a
            # key by falling back to the params `maxResults` setting.
            if 'isLast' in response:
                has_more_pages = bool(not response["isLast"])

            self.next_page_num = response.get("nextPageToken") or None

            if page:
                yield page
