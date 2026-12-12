import io
import json
import unittest
from urllib.error import HTTPError

from flowforge_trello_client import RemoteError, TrelloClient


def oid(n):
    return f"{n:024x}"


def card(n=1, **fields):
    return dict(
        id=oid(n),
        idBoard=oid(20),
        idList=oid(30),
        name="Task",
        desc="Body",
        closed=False,
        shortLink="abcd1234",
        labels=[],
        **fields,
    )


class ClientTests(unittest.TestCase):
    def client(self, *responses):
        self.requests = []
        self.waits = []
        pending = iter(responses)

        def open_request(request, timeout):
            self.requests.append(request)
            result = next(pending)
            if isinstance(result, Exception):
                raise result
            return io.BytesIO(json.dumps(result).encode())

        return TrelloClient(
            "secretkey", "secrettoken", transport=open_request, sleep=self.waits.append, page_size=2
        )

    def test_card_pages_deduplicate_and_keep_cursor(self):
        client = self.client([card(3), card(2)], [card(2), card(1)], [])
        self.assertEqual([x.id for x in client.cards(oid(20))], [oid(3), oid(2), oid(1)])
        request = self.requests[1]
        self.assertIn(f"before={oid(2)}", request.full_url)
        self.assertNotIn("secret", request.full_url)
        self.assertIn("secretkey", request.get_header("Authorization"))

    def test_action_cursor_stalls(self):
        actions = [
            dict(id=oid(n), type="updateCard", idMemberCreator=oid(3), data={}) for n in (2, 1)
        ]
        with self.assertRaisesRegex(RemoteError, "pagination"):
            list(self.client(actions, actions).actions(oid(1)))

    def test_missing_and_denied_credentials(self):
        with self.assertRaises(RemoteError):
            TrelloClient("", "")
        denied = HTTPError("https://example.test/secretkey", 403, "secrettoken", {}, None)
        with self.assertRaises(RemoteError) as error:
            self.client(denied).card(oid(1))
        self.assertEqual(error.exception.code, "auth_required")
        self.assertNotIn("secret", str(error.exception))

    def test_retry_after_is_bounded_and_writes_never_retry(self):
        limited = HTTPError("", 429, "", {"Retry-After": "1000"}, None)
        self.client(limited, card()).card(oid(1))
        self.assertEqual(self.waits, [5])
        with self.assertRaises(RemoteError) as error:
            self.client(TimeoutError("secretkey")).comment(oid(1), "result")
        self.assertTrue(error.exception.ambiguous)
        self.assertEqual(len(self.requests), 1)

    def test_malformed_and_redirect(self):
        for response in ({}, HTTPError("", 302, "", {}, None)):
            with self.subTest(response=response), self.assertRaises(RemoteError):
                self.client(response).card(oid(1))
