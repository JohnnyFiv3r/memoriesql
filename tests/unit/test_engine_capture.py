"""Complete observation integrity across engine spans and physical package pages."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from memoriesql.application.engine_intake import EngineChunkSpan
from memoriesql.application.evidence_packages import PART_MAX_UTF8_BYTES, digest
from memoriesql.infrastructure.postgres.engine_capture import (
    PostgresEngineCapture,
    _checked_bytes,
    _pages,
)


class EngineEventIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        left = "Café 🍵\n"
        right = "9:15 — à Paris."
        self.text = left + right
        self.raw = self.text.encode()
        self.data_hash = digest(self.raw)
        self.parts = tuple(
            EngineChunkSpan(
                chunk_id=uuid4(),
                chunk_sha256=digest(piece.encode()),
                char_start=i,
                char_end=i + len(piece),
                byte_start=len(self.text[:i].encode()),
                byte_end=len(self.text[: i + len(piece)].encode()),
            )
            for i, piece in ((0, left), (len(left), right))
        )

    def test_same_bytes_require_the_same_full_coordinates(self) -> None:
        self.assertEqual(
            _checked_bytes(self.text, self.data_hash, self.parts), self.raw
        )
        left, right = self.parts
        for parts in (
            (),
            (left,),
            (right,),
            (right, left),
            (left, right.model_copy(update={"chunk_id": left.chunk_id})),
            (left, right.model_copy(update={"byte_start": right.byte_start - 1})),
            (left, right.model_copy(update={"char_start": right.char_start + 1})),
            (left, right.model_copy(update={"chunk_sha256": left.chunk_sha256})),
            (left,) * 257,
        ):
            with self.subTest(parts=len(parts)), self.assertRaises(ValueError):
                _checked_bytes(self.text, self.data_hash, parts)
        with self.assertRaises(ValueError):
            _checked_bytes(self.text, digest(b"another version"), self.parts)

    def test_physical_pages_keep_whole_utf8_sequences(self) -> None:
        raw = (
            b"x" * (PART_MAX_UTF8_BYTES - 1)
            + "🌐".encode()
            + b"y" * PART_MAX_UTF8_BYTES
        )
        pages = _pages(raw)
        self.assertEqual(len(pages), 3)
        self.assertEqual("".join(chunk.decode() for _, chunk in pages), raw.decode())
        seen = 0
        for offset, chunk in pages:
            self.assertEqual(offset, seen)
            self.assertLessEqual(len(chunk), PART_MAX_UTF8_BYTES)
            seen += len(chunk)
        self.assertEqual(seen, len(raw))

    def test_policy_pause_is_resumable_even_with_failed_lifecycle(self) -> None:
        capture = object.__new__(PostgresEngineCapture)
        for status, expected in (("policy_paused", "pending"), ("failed", "failed")):
            state = SimpleNamespace(execution_status=status, lifecycle="failed")
            with (
                patch.object(capture, "submit"),
                patch.object(capture, "_inspection", return_value=state),
            ):
                self.assertEqual(
                    capture.bind_accepted(
                        event_id=uuid4(),
                        text=self.text,
                        event_sha256=self.data_hash,
                        chunks=self.parts,
                    ),
                    expected,
                )
